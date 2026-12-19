# core.py -- media-transcoder encode logic (runs on the GPU host).
# Worker reads a source from blacklodge (ssh pipe, or sftp for mp4/mov), re-encodes
# to mp4/h264 (NVENC, falling back to VAAPI on the Intel iGPU), extracts text subs
# as styled sidecars, uploads, verifies, swaps in the new file and (optionally)
# refreshes Jellyfin.

import json
import os
import shlex
import subprocess
import time
import urllib.request
from pathlib import Path

from homelab_core import subtitles as subpick

# Config comes from the environment (the systemd unit's EnvironmentFile); no real
# host, key, or path lives in this public tree. See .env.example.
HOST = os.environ.get("MEDIA_TRANSCODER_SSH_HOST", "")  # ssh target holding the media, e.g. user@server
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", HOST]
REMOTE_FFPROBE = os.environ.get("MEDIA_TRANSCODER_REMOTE_FFPROBE", "/usr/lib/jellyfin-ffmpeg/ffprobe")
JF = os.environ.get("JELLYFIN_URL", "http://localhost:8096")
API_KEY = os.environ.get("JELLYFIN_API_KEY", "")
STAGE = os.environ.get("MEDIA_TRANSCODER_STAGE", "/tmp/media-transcoder")
os.makedirs(STAGE, exist_ok=True)
# Runtime log under the service's gitignored state/ dir.
STATE_DIR = Path(__file__).resolve().parents[2] / "state"
LOG = os.environ.get("MEDIA_TRANSCODER_LOG") or str(STATE_DIR / "worker.log")
TEXT_SUB_CODECS = ("ass", "ssa", "srt", "subrip")
SUB_EXTS = (".srt", ".ass", ".ssa", ".vtt")
STYLED_TITLE = "English (styled)"  # media-concierge's legacy muxed track
HDR_TRANSFERS = ("smpte2084", "arib-std-b67")  # PQ, HLG
# Vulkan device for libplacebo tone mapping: an index or a name substring
VULKAN_DEVICE = os.environ.get("MEDIA_TRANSCODER_VULKAN_DEVICE", "NVIDIA")


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg
    print(line)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def run(cmd, **kw):
    return subprocess.run(cmd, check=False, capture_output=True, text=True, **kw)


def ssh(cmdstring):
    return run(SSH + [cmdstring])


def needs_seek(fmt):
    """mp4/mov can keep the index (moov) after the media data (e.g. WEBRips laid out
    ftyp/free/mdat/moov). Through a pipe ffmpeg reaches the moov only after the data
    has gone by and fails ("Invalid data found when processing input", then a
    misleading "Function not implemented" from the filter graph). Those sources
    are read over sftp, which can seek; everything else streams through the ssh
    pipe, which is ~6x faster than libssh's sftp."""
    names = (fmt.get("format_name") or "").split(",")
    return "mp4" in names or "mov" in names


def pipe_ffmpeg(args, path, seek=False):
    """Run ffmpeg on the remote source; "pipe:0" in args is the input. With
    seek=True it is replaced by an sftp:// URL (raw path; libssh uses the same
    key as ssh) instead of piping `cat` over ssh."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    if seek:
        url = "sftp://" + HOST + path
        return run(cmd + [url if a == "pipe:0" else a for a in args])
    src = subprocess.Popen(SSH + ["cat " + shlex.quote(path)], stdout=subprocess.PIPE)
    ff = subprocess.run(cmd + args, stdin=src.stdout, check=False, capture_output=True, text=True)
    assert src.stdout is not None  # stdout=PIPE always sets it
    src.stdout.close()
    src.wait()
    return ff


def ff_error(stderr):
    """The first error is the cause; the last lines are often only its fallout."""
    lines = [ln for ln in (stderr or "").strip().splitlines() if ln.strip()]
    if len(lines) <= 3:
        return " | ".join(lines)[-400:]
    return (" | ".join(lines[:2]) + " | ... | " + lines[-1])[-400:]


def ffprobe_remote(path):
    r = ssh(shlex.quote(REMOTE_FFPROBE) +
            " -v error -show_streams -show_entries format=duration,format_name -of json " +
            shlex.quote(path))
    if r.returncode != 0:
        raise RuntimeError("remote ffprobe failed: " + (r.stderr or "").strip()[-200:])
    return json.loads(r.stdout)


def pick_audio(streams):
    for s in streams:
        if s.get("codec_type") == "audio" and s.get("disposition", {}).get("default"):
            return s
    for s in streams:
        if s.get("codec_type") == "audio":
            return s
    raise RuntimeError("no audio stream found")


def audio_args(streams):
    """Keep EVERY audio track (dubs, original language, commentary) so the TV
    player can switch between them. The default track goes first and is the only
    one flagged default: the TV's browser direct-plays the first track of an mp4.
    AAC tracks are copied, anything else becomes AAC. Returns the -map/-c/-disposition
    args for all audio outputs."""
    first = pick_audio(streams)
    tracks = [first] + [s for s in streams if s.get("codec_type") == "audio" and s is not first]
    maps, codecs = [], []
    for n, a in enumerate(tracks):
        maps += ["-map", "0:" + str(a.get("index", 1))]
        if a.get("codec_name") == "aac":
            codecs += [f"-c:a:{n}", "copy"]
        else:
            codecs += [f"-c:a:{n}", "aac", f"-b:a:{n}", "256k"]
        codecs += [f"-disposition:a:{n}", "default" if n == 0 else "0"]
    return maps, codecs


def text_subs(streams):
    return [s for s in streams
            if s.get("codec_type") == "subtitle" and
            (s.get("codec_name") or "").lower() in TEXT_SUB_CODECS]


def is_friendly(fmt, streams):
    if "mp4" not in (fmt.get("format_name") or "").split(","):
        return False
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    return v.get("codec_name") == "h264" and a.get("codec_name") == "aac"


def main_video(streams):
    return next((s for s in streams if s.get("codec_type") == "video"
                 and not s.get("disposition", {}).get("attached_pic")), {})


def is_hdr(streams):
    """PQ (HDR10 / HDR10+ / Dolby Vision base layer) or HLG video."""
    return main_video(streams).get("color_transfer") in HDR_TRANSFERS


def can_copy_video(streams):
    """8-bit 4:2:0 SDR h264 already plays on the TV, so only the container (and maybe the
    audio) needs changing: copy the video stream instead of re-encoding it. Re-encoding
    h264 at constqp 24 made Irma Vep 41% larger (4.8 -> 6.7 GB) and took 18 min.
    10-bit (High 10), 4:2:2/4:4:4 or HDR h264 still gets re-encoded."""
    v = main_video(streams)
    return (v.get("codec_name") == "h264" and v.get("pix_fmt") in ("yuv420p", "yuvj420p")
            and not is_hdr(streams))


def tonemap_attempts(amap, ac, local_mp4):
    """HDR -> SDR bt709. The plain tiers only squash 10-bit PQ into 8 bits: the TV
    then shows it washed out (Bringing Out the Dead, 2026-12-06). libplacebo on the
    NVIDIA GPU over Vulkan (~113 fps on a 1080p HDR10+DV clip; it also applies a Dolby
    Vision RPU), then the CPU zscale+tonemap chain (~71 fps) into NVENC, then into VAAPI.
    ffmpeg 6.1 still copies the source's mastering/light-level side data onto the
    output stream; with bt709 transfer players and Jellyfin treat it as SDR."""
    sdr = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    nvenc = ["-c:v", "h264_nvenc", "-rc", "constqp", "-qp", "24"] + sdr
    tail = ac + ["-sn", "-movflags", "+faststart", local_mp4]
    zscale = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
              "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,")
    placebo = ("hwupload,libplacebo=tonemapping=bt.2390:colorspace=bt709:"
               "color_primaries=bt709:color_trc=bt709:range=tv:format=yuv420p,"
               "hwdownload,format=yuv420p")
    return [
        ["-init_hw_device", "vulkan=vk:" + VULKAN_DEVICE, "-filter_hw_device", "vk",
         "-i", "pipe:0", "-map", "0:V:0"] + amap + ["-vf", placebo] + nvenc + tail,
        ["-i", "pipe:0", "-map", "0:V:0"] + amap +
        ["-vf", zscale + "format=yuv420p"] + nvenc + tail,
        ["-vaapi_device", "/dev/dri/renderD128", "-i", "pipe:0", "-map", "0:V:0"] + amap +
        ["-vf", zscale + "format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "24",
         "-b:v", "0"] + sdr + tail,
    ], ["NVIDIA-tonemap", "CPU-tonemap", "CPU-tonemap-VAAPI"]


def encode(source, streams, local_mp4, seek=False):
    amap, ac = audio_args(streams)
    if is_hdr(streams):
        # never the plain tiers: their output would look washed out
        attempts, labels = tonemap_attempts(amap, ac, local_mp4)
        return run_attempts(attempts, labels, source, local_mp4, seek)
    remux = []
    if can_copy_video(streams):
        # R: remux, video copied as-is (seconds, same quality and size); falls through
        # to the re-encode tiers if the copy fails (e.g. missing timestamps).
        remux = [["-fflags", "+genpts", "-i", "pipe:0", "-map", "0:V:0"] + amap + [
                  "-c:v", "copy"] + ac + ["-sn", "-movflags", "+faststart", local_mp4]]
    attempts = remux + [
        # A: NVIDIA full-GPU (NVDEC decode + NVENC encode) — handles 10-bit HEVC
        ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i", "pipe:0",
         "-map", "0:V:0"] + amap + ["-vf", "scale_cuda=format=nv12",
         "-c:v", "h264_nvenc", "-rc", "constqp", "-qp", "24"] + ac +
        ["-sn", "-movflags", "+faststart", local_mp4],
        # B: GPU decode + GPU encode (iGPU VAAPI)
        ["-vaapi_device", "/dev/dri/renderD128", "-hwaccel", "vaapi",
         "-hwaccel_output_format", "vaapi", "-i", "pipe:0",
         "-map", "0:V:0"] + amap + ["-vf", "scale_vaapi=format=nv12",
         "-c:v", "h264_vaapi", "-qp", "24", "-b:v", "0"] + ac +
        ["-sn", "-movflags", "+faststart", local_mp4],
        # C: CPU decode + GPU encode (fallback: av1, odd profiles, 10-bit hevc)
        ["-vaapi_device", "/dev/dri/renderD128", "-i", "pipe:0",
         "-map", "0:V:0"] + amap + ["-vf", "format=nv12,hwupload",
         "-c:v", "h264_vaapi", "-qp", "24", "-b:v", "0"] + ac +
        ["-sn", "-movflags", "+faststart", local_mp4],
    ]
    labels = ["remux"] * len(remux) + ["NVIDIA", "GPU-decode", "CPU-decode"]
    return run_attempts(attempts, labels, source, local_mp4, seek)


def run_attempts(attempts, labels, source, local_mp4, seek):
    for n, args in enumerate(attempts):
        ff = pipe_ffmpeg(args, source, seek=seek)
        if ff.returncode == 0 and os.path.exists(local_mp4) and os.path.getsize(local_mp4) > 1_000_000:
            return labels[n]
        if os.path.exists(local_mp4):
            os.remove(local_mp4)
        log(labels[n] + " attempt failed: " + ff_error(ff.stderr))
    return None


def existing_sub_langs(outdir, base):
    """Languages that already have a sidecar for this video on the media host
    (`<base>.<lang>[.flags].<ext>`), e.g. media-concierge's
    `<base>.en.styled.ass` / `<base>.en.default.srt`. Those are never extracted again or overwritten."""
    r = ssh("ls -1 " + shlex.quote(outdir))
    langs = set()
    for name in r.stdout.splitlines():
        stem, ext = os.path.splitext(name)
        if ext.lower() in SUB_EXTS and stem.startswith(base + "."):
            langs.add(subpick.lang_key(stem[len(base) + 1:].split(".")[0]))
    return langs


def extract_subs(source, streams, base, outdir, seek=False):
    """Text subs -> sidecars, ONE per language: the primary track (the one with
    the dialogue, not forced / signs / SDH-on-a-tie; see homelab_core.subtitles),
    skipping languages that already have a sidecar. All candidates come out of a
    single read of the source; returns [(local path, remote name)]."""
    have = existing_sub_langs(outdir, base)
    by_lang = {}
    for s in text_subs(streams):
        tags = s.get("tags") or {}
        lang = subpick.lang_key(tags.get("language") or "und")
        if lang in have:
            continue
        codec = (s.get("codec_name") or "").lower()
        ext = "ass" if codec in ("ass", "ssa") else "srt"
        by_lang.setdefault(lang, []).append({
            "index": s["index"], "ext": ext, "title": tags.get("title", ""),
            "forced": bool((s.get("disposition") or {}).get("forced")),
            "hearing_impaired": bool((s.get("disposition") or {}).get("hearing_impaired")),
            "cues": subpick.frames_tag(tags),
            "local": os.path.join(STAGE, f"{base}.s{s['index']}.{ext}")})
    tracks = [t for ts in by_lang.values() for t in ts]
    if not tracks:
        return []
    args = ["-i", "pipe:0"]
    for t in tracks:
        args += ["-map", "0:" + str(t["index"]), "-c:s", "copy", t["local"]]
    ff = pipe_ffmpeg(args, source, seek=seek)
    if ff.returncode != 0:
        log("sub extract warnings: " + ff_error(ff.stderr))
    sidecars = []
    for lang, ts in by_lang.items():
        ok = [t for t in ts if os.path.exists(t["local"]) and os.path.getsize(t["local"]) > 100]
        for t in ok:
            if t["cues"] is None:
                with open(t["local"], encoding="utf-8", errors="replace") as f:
                    t["cues"] = subpick.cue_count(f.read())
        best = subpick.pick_primary(ok)
        for t in ts:
            if t is not best and os.path.exists(t["local"]):
                os.remove(t["local"])
        if not best:
            continue
        # a styled track media-concierge muxed into an mkv goes under its styled name;
        # media-concierge writes the default SRT from it (never a default .ass: a
        # client without libass would need a burn-in transcode)
        rname = (f"{base}.{lang}.styled.ass" if best["title"] == STYLED_TITLE
                 else f"{base}.{lang}.{best['ext']}")
        log(f"sub {lang}: track {best['index']} ({best['cues']} cues) of {len(ts)}")
        sidecars.append((best["local"], rname))
    return sidecars


def verify_output(local_mp4, src_dur):
    pr = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
              "-of", "csv=p=0", local_mp4])
    odur = float(pr.stdout.strip() or 0)
    if src_dur and odur < src_dur * 0.85:
        raise RuntimeError(f"duration mismatch: out {odur:.1f}s vs source {src_dur:.1f}s")
    # JSON, not csv: csv appends an empty field per stream side-data entry, so an
    # encode that carried HDR metadata over read "h264,," and was rejected.
    pr2 = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=codec_name,color_transfer", "-of", "json", local_mp4])
    v = (json.loads(pr2.stdout or "{}").get("streams") or [{}])[0]
    if v.get("codec_name") != "h264":
        raise RuntimeError(f"output codec is {v.get('codec_name')}, expected h264")
    if v.get("color_transfer") in HDR_TRANSFERS:
        raise RuntimeError("output is still HDR (" + v["color_transfer"] + "), not tone-mapped")


def refresh_library():
    req = urllib.request.Request(JF + "/Library/Refresh?api_key=" + API_KEY,
                                 method="POST", data=b"")
    urllib.request.urlopen(req, timeout=30)


def install_output(local_mp4, remote_mp4):
    """Upload under a temporary name beside the target, byte-verify it, then rename
    it into place (atomic on one filesystem). An mp4 source has the same path as its
    output: uploading straight over it and then removing "the original" deleted the
    new file (lost S01E05 of a show, 2026-11-09). The caller removes a source only
    when it is a different file."""
    tmp = remote_mp4 + ".partial"
    # scp SFTP mode: raw paths, no shell quoting
    up = run(["scp", "-o", "BatchMode=yes", local_mp4, HOST + ":" + tmp])
    if up.returncode != 0:
        ssh("rm -f " + shlex.quote(tmp))
        raise RuntimeError("scp upload failed: " + up.stderr.strip()[-200:])
    chk = ssh("stat -c %s " + shlex.quote(tmp))
    if chk.stdout.strip() != str(os.path.getsize(local_mp4)):
        ssh("rm -f " + shlex.quote(tmp))
        raise RuntimeError("remote size mismatch; original kept")
    mv = ssh("mv -f " + shlex.quote(tmp) + " " + shlex.quote(remote_mp4))
    if mv.returncode != 0:
        raise RuntimeError("rename into place failed (original kept, upload at " + tmp + "): "
                           + mv.stderr.strip()[-150:])


def process_job(job):
    """Returns a short result string; raises on failure. Original is only
    removed after the replacement is uploaded and byte-verified. Details for
    the owner notification accumulate in job["result_info"] as steps finish
    (so a failure after the swap still reports replaced=True)."""
    info = job.setdefault("result_info", {})
    source = job["source"]
    if not source or not isinstance(source, str):
        raise RuntimeError("bad job: missing source")
    stem = os.path.splitext(source)[0]
    base = os.path.basename(stem)
    outdir = os.path.dirname(source)
    local_mp4 = os.path.join(STAGE, base + ".mp4")
    remote_mp4 = outdir + "/" + base + ".mp4"
    t0 = time.time()

    # An .mkv beside an existing .mp4 of the same name would overwrite it on upload.
    if remote_mp4 != source and ssh("test -e " + shlex.quote(remote_mp4)).returncode == 0:
        raise RuntimeError("output already exists, not overwriting: " + remote_mp4)
    if remote_mp4 == source and not job.get("replace", True):
        raise RuntimeError("mp4 source with replace=false: the output would overwrite it")

    probe = ffprobe_remote(source)
    streams = probe.get("streams", [])
    fmt = probe.get("format", {})
    src_dur = float(fmt.get("duration") or 0)

    if is_friendly(fmt, streams):
        return "already-friendly"

    seek = needs_seek(fmt)
    mode = encode(source, streams, local_mp4, seek=seek)
    if not mode:
        raise RuntimeError("encode failed (all modes)")
    info.update(mode=mode, out_bytes=os.path.getsize(local_mp4))
    log("encode ok via " + mode + " (" + str(int(time.time() - t0)) + "s, " +
        str(round(os.path.getsize(local_mp4) / 1e6)) + "MB)")

    verify_output(local_mp4, src_dur)

    sidecars = []
    if job.get("extract_subs", True):
        sidecars = extract_subs(source, streams, base, outdir, seek=seek)
        for _, rname in sidecars:
            log("sub sidecar: " + rname)
    info["subs"] = len(sidecars)

    install_output(local_mp4, remote_mp4)
    for lf, rname in sidecars:
        run(["scp", "-o", "BatchMode=yes", lf, HOST + ":" + outdir + "/" + rname])

    for f in [local_mp4] + [lf for lf, _ in sidecars]:
        try:
            os.remove(f)
        except OSError:
            pass

    if remote_mp4 == source:  # mp4 source: the rename above already replaced it
        info["replaced"] = True
    elif job.get("replace", True):
        rm = ssh("rm " + shlex.quote(source))
        if rm.returncode != 0:
            return "uploaded (original rm failed: " + rm.stderr.strip()[-150:] + ")"
        info["replaced"] = True
    info["output"] = remote_mp4
    info["secs"] = int(time.time() - t0)

    if job.get("refresh", True):
        refresh_library()

    return "ok via " + mode + " (" + str(int(time.time() - t0)) + "s)"