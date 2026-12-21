"""Zero-GUI programmatic Melodyne 5 ARA reader/patcher & headless workflow.

Parses Celemony's GNBKVAi (zlib-compressed self-describing binary key-value archive)
stored inside REAPER's `<ARA com.celemony.ara.chunk.*>` project blocks, allowing
editable note-level pitch & drift edits without touching
the desktop GUI, mouse, or keyboard.
"""
from __future__ import annotations

import base64
import math
import re
import shutil
import struct
import subprocess as sp
import time
import uuid
import zlib
from pathlib import Path
from typing import Callable

import numpy as np
import soundfile as sf

HERE = Path(__file__).resolve().parent
import reaper_host as host
MELODYNE_TEMPLATE = HERE / "Melodyne空轨.rpp"
ARA_PATTERN = re.compile(
    r"(?ms)(^  <ARA com\.celemony\.ara\.[^\r\n]+\r?\n    <BIN\r?\n)(.*?)(\r?\n    >\r?\n  >)"
)
FIELD_FMT = {"b": "B", "i": "i", "l": "q", "f": "f", "d": "d", "^": "Q", "q": "q"}


class MelodyneArchive:
    """In-place typed reader/editor for Melodyne 5 GNBKVAi ARA chunks."""

    def __init__(self, raw_bytes: bytes):
        if len(raw_bytes) < 20 or raw_bytes[:7] != b"GNBKVAi":
            raise ValueError("不支持的 Melodyne ARA 头部格式（期望 GNBKVAi）")
        self.magic, self.version, self.count, comp_len = struct.unpack("<8sIII", raw_bytes[:20])
        self.dec = bytearray(zlib.decompress(raw_bytes[20:]))
        self._parse()

    def _parse(self) -> None:
        dec = self.dec
        off = 0
        num_keys = struct.unpack_from("<I", dec, off)[0]
        off += 4
        keys: list[str] = []
        for _ in range(num_keys):
            klen = struct.unpack_from("<I", dec, off)[0]
            off += 4
            keys.append(dec[off : off + klen].decode("utf-8", errors="replace"))
            off += klen

        num_classes = struct.unpack_from("<I", dec, off)[0]
        off += 4
        classes = []
        for ci in range(num_classes):
            nlen = struct.unpack_from("<I", dec, off)[0]
            off += 4
            cname = dec[off : off + nlen].decode("utf-8", errors="replace")
            off += nlen
            pv, nfields = struct.unpack_from("<II", dec, off)
            off += 8
            fields = []
            rel = 0
            for _ in range(nfields):
                kid, fcnt = struct.unpack_from("<II", dec, off)
                off += 8
                tchar = chr(dec[off])
                off += 1
                tsize = struct.unpack_from("<I", dec, off)[0]
                off += 4
                fields.append((keys[kid], fcnt, tchar, tsize, rel))
                rel += tsize * fcnt
            classes.append((ci, cname, pv, fields))

        num_objs = struct.unpack_from("<I", dec, off)[0]
        off += 4
        cids = struct.unpack_from(f"<{num_objs}I", dec, off)
        off += num_objs * 4
        num_live = struct.unpack_from("<I", dec, off)[0]
        off += 4
        live_ids = struct.unpack_from(f"<{num_live}I", dec, off)
        off += num_live * 4

        obj_meta: dict[int, tuple[str, dict[str, tuple[int, str]]]] = {}
        for oid in live_ids:
            total_bytes = struct.unpack_from("<I", dec, off)[0]
            cid = cids[oid]
            if cid >= num_classes:
                off += 4 + total_bytes
                continue
            _, cname, _, fields = classes[cid]
            fmap = {
                fn: (off + 8 + rel, tc)
                for fn, fc, tc, ts, rel in fields
                if fc == 1 and tc in FIELD_FMT
            }
            obj_meta[oid] = (cname, fmap)
            off += 4 + total_bytes

        self.keys = keys
        self.classes = classes
        self.obj_meta = obj_meta

    def has_field(self, oid: int, field_name: str) -> bool:
        entry = self.obj_meta.get(oid)
        return bool(entry and field_name in entry[1])

    def get(self, oid: int, field_name: str):
        pos, tc = self.obj_meta[oid][1][field_name]
        return struct.unpack_from("<" + FIELD_FMT[tc], self.dec, pos)[0]

    def set(self, oid: int, field_name: str, value) -> None:
        pos, tc = self.obj_meta[oid][1][field_name]
        struct.pack_into("<" + FIELD_FMT[tc], self.dec, pos, value)

    def read_gnstring(self, oid: int) -> str:
        """Decode a GNString object's UTF-8 text from its variable-length tail."""
        entry = self.obj_meta.get(oid)
        if not entry or entry[0] != "GNString" or not entry[1]:
            return ""
        first_pos = min(pos for pos, _ in entry[1].values())
        obj_off = first_pos - 8
        total_bytes = struct.unpack_from("<I", self.dec, obj_off)[0]
        fixed_bytes = struct.unpack_from("<I", self.dec, obj_off + 4)[0]
        extra = self.dec[obj_off + 8 + fixed_bytes : obj_off + 4 + total_bytes]
        if len(extra) >= 20:
            slen = struct.unpack_from("<I", extra, 16)[0]
            if 20 + slen <= len(extra):
                return extra[20 : 20 + slen].rstrip(b"\0").decode("utf-8", errors="replace")
        return extra.decode("utf-8", errors="ignore").rstrip("\0")

    def elements(self, source_name: str | None = None) -> list[int]:
        """Return MUElement OIDs sorted by startTime, optionally filtered to one audio source filename."""
        allowed_custom_sources: set[int] | None = None
        if source_name:
            needle = Path(source_name).name.lower()
            allowed_custom_sources = set()
            for s_oid, (cn, _) in self.obj_meta.items():
                if cn == "MUAraAudioSource" and self.has_field(s_oid, "persistentID") and self.has_field(s_oid, "customAudioSource"):
                    pid = self.read_gnstring(self.get(s_oid, "persistentID"))
                    if needle == Path(pid).name.lower():
                        allowed_custom_sources.add(self.get(s_oid, "customAudioSource"))

        oids = []
        for oid, (cn, _) in self.obj_meta.items():
            if cn != "MUElement":
                continue
            if allowed_custom_sources is not None:
                try:
                    pac = self.get(oid, "principalAudioComponent")
                    asc = self.get(pac, "audioSourceComponent")
                    asi = self.get(asc, "audioSourceItem")
                    asd = self.get(asi, "audioSourceDescription")
                    aus = self.get(asd, "audioSource")
                except (KeyError, TypeError):
                    continue
                if aus not in allowed_custom_sources:
                    continue
            oids.append(oid)
        oids.sort(key=lambda oid: self.get(oid, "startTime"))
        return oids

    def source_pitch_center(self, elem_oid: int) -> float:
        """Read original unedited pitchCenter (cents) from MUAudioSourcePrincipalItem if available."""
        if self.has_field(elem_oid, "principalAudioComponent"):
            pac = self.get(elem_oid, "principalAudioComponent")
            if pac in self.obj_meta and self.has_field(pac, "audioSourceComponent"):
                asc = self.get(pac, "audioSourceComponent")
                if asc in self.obj_meta and self.has_field(asc, "audioSourceItem"):
                    asi = self.get(asc, "audioSourceItem")
                    if asi in self.obj_meta and self.has_field(asi, "pitchCenter"):
                        return float(self.get(asi, "pitchCenter"))
        return float(self.get(elem_oid, "pitchCenter"))

    def set_note_pitch(
        self,
        elem_oid: int,
        target_cents: float,
        *,
        drift_factor: float | None = None,
        mod_factor: float | None = None,
    ) -> None:
        """Apply a non-destructive Melodyne 5 note pitch/drift edit to one MUElement."""
        src_pc = self.source_pitch_center(elem_oid)
        self.set(elem_oid, "pitchCenter", float(target_cents))
        if drift_factor is not None and self.has_field(elem_oid, "pitchDriftFactor"):
            self.set(elem_oid, "pitchDriftFactor", float(drift_factor))
        if mod_factor is not None and self.has_field(elem_oid, "pitchModulationFactor"):
            self.set(elem_oid, "pitchModulationFactor", float(mod_factor))

        if self.has_field(elem_oid, "noteRealization"):
            nr = self.get(elem_oid, "noteRealization")
            if nr in self.obj_meta:
                if self.has_field(nr, "pitchWasSetManually"):
                    self.set(nr, "pitchWasSetManually", 1)
                if self.has_field(nr, "pitchQuantization"):
                    # Keep 0.0 so Melodyne honors exact target_cents even for partial strength (e.g. 85%).
                    self.set(nr, "pitchQuantization", 0.0)
                if drift_factor is not None and self.has_field(nr, "pitchDriftWasSetManually"):
                    self.set(nr, "pitchDriftWasSetManually", 1)
                nearest_semi_cents = round(target_cents / 100.0) * 100.0
                if self.has_field(nr, "originalPitchDeviation"):
                    self.set(nr, "originalPitchDeviation", float((src_pc - nearest_semi_cents) / 50.0))
                if self.has_field(nr, "note"):
                    note = self.get(nr, "note")
                    if note in self.obj_meta and self.has_field(note, "pitchIndex"):
                        self.set(note, "pitchIndex", int(round(target_cents / 100.0)) - 60)

    def to_bytes(self) -> bytes:
        comp = zlib.compress(bytes(self.dec), level=6)
        return struct.pack("<8sIII", self.magic, self.version, self.count, len(comp)) + comp


def extract_ara_from_rpp(rpp_text: str) -> tuple[re.Match, MelodyneArchive]:
    m = ARA_PATTERN.search(rpp_text)
    if not m:
        raise ValueError("工程中未找到 Melodyne 5 的 ARA 数据块")
    raw = base64.b64decode(m.group(2))
    return m, MelodyneArchive(raw)


def replace_ara_in_rpp(rpp_text: str, match: re.Match, archive: MelodyneArchive) -> str:
    enc = base64.b64encode(archive.to_bytes()).decode("ascii")
    lines = "\n".join("      " + enc[j : j + 128] for j in range(0, len(enc), 128))
    return rpp_text[: match.start(2)] + lines + rpp_text[match.end(2) :]


def _guid() -> str:
    return "{" + str(uuid.uuid4()).upper() + "}"


def _melodyne_vst_block(indent: str = "        ") -> str:
    if not MELODYNE_TEMPLATE.is_file():
        raise FileNotFoundError(f"缺少 Melodyne 模板：{MELODYNE_TEMPLATE}")
    txt = MELODYNE_TEMPLATE.read_text(encoding="utf-8")
    m = re.search(r"(?ms)^([ ]+)<VST \"VST3: Melodyne[^\n]*\n.*?^\1>\n", txt)
    if not m:
        raise ValueError("Melodyne空轨.rpp 模板中未找到 Melodyne VST3 插件块")
    orig_indent = m.group(1)
    lines = []
    for line in m.group(0).splitlines():
        body = line[len(orig_indent) :] if line.startswith(orig_indent) else line.lstrip()
        lines.append(indent + body)
    return "\n".join(lines) + "\n"


def _rpp_item(rel_file: str, pos: float, length: float, mute: int = 0, take_fx: str = "") -> str:
    name = Path(rel_file).name
    return f"""    <ITEM
      POSITION {pos:.9f}
      LENGTH {length:.9f}
      LOOP 0
      MUTE {mute} 0
      IGUID {_guid()}
      NAME "{name}"
      SOFFS 0
      PLAYRATE 1 1 0 -1 0 0.0025
      GUID {_guid()}
      <SOURCE WAVE
        FILE "{rel_file}"
      >
{take_fx}    >
"""


def build_melodyne_shell_rpp(
    dry_rel: str,
    dry_len: float,
    *,
    t_start: float = 0.0,
    bpm: float = 120.0,
    track_name: str = "Melodyne 模仿修音",
    ref_rel: str | None = None,
    ref_len: float = 0.0,
    ref_name: str = "参考轨对照（静音）",
) -> str:
    vst_block = _melodyne_vst_block("        ")
    take_fx = f"""      <TAKEFX
        SHOW 0
        LASTSEL 0
        DOCKED 0
        BYPASS 0 0 0
{vst_block}        WAK 0 0
      >
"""
    tracks = [
        f"""  <TRACK {_guid()}
    NAME "{track_name}"
    PEAKCOL 24610961
    VOLPAN 1 0 -1 -1 1
    MUTESOLO 0 0 0
    ISBUS 0 0
    MAINSEND 1 0
    FX 1
{_rpp_item(dry_rel, t_start, dry_len, mute=0, take_fx=take_fx)}  >
"""
    ]
    if ref_rel and ref_len > 0:
        tracks.append(
            f"""  <TRACK {_guid()}
    NAME "{ref_name}"
    PEAKCOL 23561051
    VOLPAN 0.75 0 -1 -1 1
    MUTESOLO 1 0 0
    ISBUS 0 0
    MAINSEND 1 0
    FX 1
{_rpp_item(ref_rel, t_start, ref_len, mute=0)}  >
"""
        )
    tracks.append(
        f"""  <TRACK {_guid()}
    NAME "原始干声备份（静音）"
    PEAKCOL 24738169
    VOLPAN 1 0 -1 -1 1
    MUTESOLO 1 0 0
    ISBUS 0 0
    MAINSEND 1 0
    FX 1
{_rpp_item(dry_rel, t_start, dry_len, mute=0)}  >
"""
    )
    return f"""<REAPER_PROJECT 0.1 "7.83/win64" 0 0
  RIPPLE 0 0
  TIMELOCKMODE 0
  TEMPO {bpm:g} 4 4 0
  SAMPLERATE 48000 1 0
  RECORD_PATH "Media" ""
  ZOOM 4.3 0 0
{"".join(tracks)}>
"""


def _run_headless_reaper(
    rpp_path: Path,
    lua_code: str,
    *,
    timeout: float = 120.0,
    check_cancel: Callable[[], None] | None = None,
) -> str:
    reaper_exe = host.executable()
    if not reaper_exe.is_file():
        raise FileNotFoundError(f"未找到 REAPER：{reaper_exe}")
    job = "mel_" + uuid.uuid4().hex[:10]
    lua = rpp_path.parent / f".{job}.lua"
    log = rpp_path.parent / f".{job}.log"
    ini = host.config().with_name(f"{job}.ini")
    shutil.copyfile(host.config(), ini)
    lua.write_text(lua_code.replace("__LOG__", str(log)), encoding="utf-8")

    si = sp.STARTUPINFO()
    si.dwFlags |= sp.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    proc = None
    deadline = time.time() + timeout
    try:
        proc = sp.Popen(
            [str(reaper_exe), "-newinst", "-nosplash", "-cfgfile", str(ini), str(rpp_path), str(lua)],
            startupinfo=si,
        )
        while proc.poll() is None:
            if check_cancel:
                check_cancel()
            if time.time() > deadline:
                proc.terminate()
                proc.wait(15)
                raise RuntimeError("后台 Melodyne REAPER 实例超时")
            time.sleep(0.2)
        return log.read_text(encoding="utf-8", errors="replace") if log.exists() else "NO_LOG"
    except BaseException:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except Exception:
                proc.kill()
        raise
    finally:
        for f in (lua, log, ini, ini.with_name(f"{job}-wndpos.ini"), rpp_path.with_suffix(".rpp-UNDO")):
            f.unlink(missing_ok=True)


def run_melodyne_native_analysis(
    rpp_path: Path,
    duration: float,
    *,
    check_cancel: Callable[[], None] | None = None,
) -> None:
    """Open rpp_path in hidden REAPER so Melodyne 5 performs native ARA analysis and saves ARA chunk."""
    min_wait = max(5.0, min(20.0, duration * 0.08 + 3.5))
    max_wait = max(25.0, min(140.0, duration * 0.45 + 22.0))
    rpp_str = str(rpp_path)
    lua = f"""local r = reaper
local p = r.EnumProjects(-1)
local log = assert(io.open([[__LOG__]], "w"))
local t0 = r.time_precise()
local last_check = t0 + {min_wait:.2f}
local prev_size = -1
local stable_hits = 0

local function file_info(path)
  local f = io.open(path, "rb")
  if not f then return 0, false end
  local data = f:read("*a")
  f:close()
  return #data, data:find("<ARA com.celemony.ara.", 1, true) ~= nil
end

local function loop()
  local now = r.time_precise()
  if now < last_check then
    return r.defer(loop)
  end
  local tr = r.GetTrack(p, 0)
  local it = tr and r.GetTrackMediaItem(tr, 0)
  local tk = it and r.GetActiveTake(it)
  local has_mel = (tk and r.TakeFX_GetCount(tk) >= 1 and not r.TakeFX_GetOffline(tk, 0))
    or (tr and r.TrackFX_GetCount(tr) >= 1 and not r.TrackFX_GetOffline(tr, 0))
  if not has_mel then
    log:write("ERR_MELODYNE_OFFLINE\\n"); log:close()
    r.Main_OnCommand(40004, 0)
    return
  end
  r.Main_SaveProject(p, false)
  local sz, has_ara = file_info([[{rpp_str}]])
  log:write(string.format("t=%.1f size=%d ara=%s\\n", now - t0, sz, tostring(has_ara)))
  log:flush()
  if has_ara and sz > 12000 then
    if prev_size > 0 and math.abs(sz - prev_size) <= 256 then
      stable_hits = stable_hits + 1
    else
      stable_hits = 0
    end
    prev_size = sz
    if stable_hits >= 1 then
      log:write("OK_ANALYZED\\n"); log:close()
      r.Main_OnCommand(40004, 0)
      return
    end
  end
  if now - t0 >= {max_wait:.2f} then
    log:write(has_ara and "OK_ANALYZED_MAXWAIT\\n" or "ERR_NO_ARA\\n")
    log:close()
    r.Main_OnCommand(40004, 0)
    return
  end
  last_check = now + 2.5
  r.defer(loop)
end
r.defer(loop)
"""
    out = _run_headless_reaper(rpp_path, lua, timeout=max_wait + 45.0, check_cancel=check_cancel)
    if "OK_ANALYZED" not in out:
        raise RuntimeError(f"Melodyne 5 原生分析未完成：{out}")


def render_melodyne_rpp_to_wav(
    rpp_path: Path,
    t_start: float,
    duration: float,
    out_wav: Path,
    *,
    check_cancel: Callable[[], None] | None = None,
) -> Path:
    """Render Track 1 of a patched Melodyne 5 ARA project directly to 24-bit WAV."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    tag = out_wav.stem
    wait_s = max(6.0, min(22.0, duration * 0.08 + 4.0))
    end_pos = t_start + math.ceil(duration * 1000.0) / 1000.0
    lua = f"""local r = reaper
local p = r.EnumProjects(-1)
local t0 = r.time_precise()
local function step()
  if r.time_precise() - t0 < {wait_s:.2f} then return r.defer(step) end
  local log = assert(io.open([[__LOG__]], "w"))
  local tr = r.GetTrack(p, 0)
  local it = tr and r.GetTrackMediaItem(tr, 0)
  local tk = it and r.GetActiveTake(it)
  local has_mel = (tk and r.TakeFX_GetCount(tk) >= 1 and not r.TakeFX_GetOffline(tk, 0))
    or (tr and r.TrackFX_GetCount(tr) >= 1 and not r.TrackFX_GetOffline(tr, 0))
  if not has_mel then
    log:write("ERR_MELODYNE_OFFLINE\\n"); log:close()
    r.Main_OnCommand(40004, 0)
    return
  end
  r.GetSetProjectInfo_String(p, "RENDER_FORMAT", "ZXZhdxgAAQ==", true)
  r.GetSetProjectInfo_String(p, "RENDER_FORMAT2", "", true)
  r.GetSetProjectInfo_String(p, "RENDER_FILE", [[{out_wav.parent}]], true)
  r.GetSetProjectInfo_String(p, "RENDER_PATTERN", [[{tag}]], true)
  for k, v in pairs({{
    RENDER_SETTINGS = 0,
    RENDER_BOUNDSFLAG = 0,
    RENDER_STARTPOS = {t_start:.9f},
    RENDER_ENDPOS = {end_pos:.9f},
    RENDER_CHANNELS = 2,
    RENDER_NORMALIZE = 0,
    RENDER_TAILFLAG = 0,
    RENDER_SRATE = 48000,
    RENDER_ADDTOPROJ = 0,
    RENDER_DITHER = 0
  }}) do r.GetSetProjectInfo(p, k, v, true) end
  r.Main_OnCommand(42230, 0)
  r.Main_SaveProject(p, false)
  log:write("OK_RENDER\\n"); log:close()
  r.Main_OnCommand(40004, 0)
end
r.defer(step)
"""
    out = _run_headless_reaper(
        rpp_path,
        lua,
        timeout=max(90.0, duration * 2.0 + wait_s + 30.0),
        check_cancel=check_cancel,
    )
    if "OK_RENDER" not in out or not out_wav.is_file():
        raise RuntimeError(f"Melodyne 5 渲染失败：{out}")
    return out_wav


def extract_reference_pitch_from_melodyne(
    rpp_path: Path,
    ref_items: list[dict],
    T: np.ndarray,
    b_praat: np.ndarray,
    *,
    t_start: float = 0.0,
) -> tuple[np.ndarray, int]:
    """Build post-Melodyne reference MIDI pitch contour directly from saved ARA MUElements.

    Combines Melodyne's exact hand-edited note pitchCenter & pitchDriftFactor with the
    voiced mask and micro-inflections from b_praat, so a Melodyne-edited reference track
    can be imitated directly without pre-rendering/gluing.
    """
    rpp_txt = rpp_path.read_text(encoding="utf-8-sig")
    try:
        _, archive = extract_ara_from_rpp(rpp_txt)
    except ValueError:
        return b_praat, 0

    b_out = b_praat.copy()
    applied_frames = 0
    cache: dict[str, list[tuple[float, float, float, float, float]]] = {}

    for item in ref_items:
        src_name = item.get("source_name")
        if not src_name:
            continue
        if src_name not in cache:
            oids = archive.elements(source_name=src_name)
            recs = []
            for oid in oids:
                st_s = float(archive.get(oid, "startTime"))
                dur_s = float(archive.get(oid, "duration"))
                tuned_pc = float(archive.get(oid, "pitchCenter"))
                src_pc = archive.source_pitch_center(oid)
                drift = float(archive.get(oid, "pitchDriftFactor")) if archive.has_field(oid, "pitchDriftFactor") else 1.0
                if dur_s > 0.01 and 2400.0 <= tuned_pc <= 10800.0:
                    recs.append((st_s, st_s + dur_s, src_pc / 100.0, tuned_pc / 100.0, max(0.0, min(1.0, drift))))
            cache[src_name] = recs

        elems = cache[src_name]
        if not elems:
            continue

        pos = float(item.get("pos", 0.0))
        length = float(item.get("len", 0.0))
        soffs = float(item.get("soffs", 0.0))
        playrate = float(item.get("playrate", 1.0))
        item_pitch = float(item.get("item_pitch", 0.0))

        t_proj = t_start + T
        in_item = np.flatnonzero((t_proj >= pos) & (t_proj < pos + length))
        if len(in_item) == 0:
            continue

        t_src = soffs + (t_proj[in_item] - pos) * playrate
        starts = np.array([e[0] for e in elems], dtype=np.float64)
        ends = np.array([e[1] for e in elems], dtype=np.float64)
        idx = np.searchsorted(starts, t_src, side="right") - 1
        valid = (idx >= 0) & (idx < len(elems))
        valid_idx = np.flatnonzero(valid)
        for k_loc in valid_idx:
            ei = int(idx[k_loc])
            if t_src[k_loc] > ends[ei]:
                continue
            frame_i = int(in_item[k_loc])
            if not np.isfinite(b_praat[frame_i]):
                continue
            _, _, src_m, tuned_m, drift = elems[ei]
            # Preserve micro-inflection relative to original note center scaled by Melodyne's drift,
            # anchored cleanly at Melodyne's edited pitchCenter + any REAPER item pitch offset.
            dev = float(np.clip(b_praat[frame_i] - item_pitch - src_m, -1.5, 1.5))
            b_out[frame_i] = tuned_m + item_pitch + dev * drift
            applied_frames += 1

    return b_out, applied_frames


def extract_reference_notes_from_melodyne(
    rpp_path: Path | None,
    ref_items: list[dict],
    t_start: float,
    duration: float,
    *,
    ref_semitones: float = 0.0,
    archive: MelodyneArchive | None = None,
) -> list[tuple[float, float, float, float]]:
    """Extract reference Melodyne MUElement notes mapped to relative [0, duration] seconds.

    Returns sorted list of (t0_rel, t1_rel, dur_s, tuned_pc_cents).
    """
    if not ref_items:
        return []
    if archive is None:
        if rpp_path is None or not rpp_path.is_file():
            return []
        try:
            _, archive = extract_ara_from_rpp(rpp_path.read_text(encoding="utf-8-sig"))
        except ValueError:
            return []

    shift_cents = float(ref_semitones) * 100.0
    notes: list[tuple[float, float, float, float]] = []
    cache: dict[str, list[tuple[float, float, float]]] = {}

    for item in ref_items:
        src_name = item.get("source_name")
        if not src_name:
            continue
        if src_name not in cache:
            recs: list[tuple[float, float, float]] = []
            for oid in archive.elements(source_name=src_name):
                st_s = float(archive.get(oid, "startTime"))
                dur_s = float(archive.get(oid, "duration"))
                tuned_pc = float(archive.get(oid, "pitchCenter"))
                if dur_s >= 0.03 and 2400.0 <= tuned_pc <= 10800.0 and math.isfinite(tuned_pc):
                    recs.append((st_s, dur_s, tuned_pc))
            cache[src_name] = recs

        elems = cache[src_name]
        if not elems:
            continue

        pos = float(item.get("pos", 0.0))
        length = float(item.get("len", 0.0))
        soffs = float(item.get("soffs", 0.0))
        playrate = max(1e-4, float(item.get("playrate", 1.0)))
        item_pitch_c = float(item.get("item_pitch", 0.0)) * 100.0

        for st_s, dur_s, tuned_pc in elems:
            t0_proj = pos + (st_s - soffs) / playrate
            t1_proj = pos + (st_s + dur_s - soffs) / playrate
            if t1_proj <= pos or t0_proj >= pos + length:
                continue
            t0_clip = max(pos, t0_proj)
            t1_clip = min(pos + length, t1_proj)
            t0_rel = t0_clip - t_start
            t1_rel = t1_clip - t_start
            if t1_rel <= 0.0 or t0_rel >= duration:
                continue
            dur_rel = t1_rel - t0_rel
            if dur_rel >= 0.025:
                notes.append((t0_rel, t1_rel, dur_rel, tuned_pc + item_pitch_c + shift_cents))

    notes.sort(key=lambda r: r[0])
    return notes


_MAJOR_SCALE_OFFSETS = np.array([0, 2, 4, 5, 7, 9, 11], dtype=np.int32)
_KEY_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]


def _detect_diatonic_scale(
    aligned_ref_midi: np.ndarray,
    ref_notes: list[tuple[float, float, float, float]] | None = None,
    vocal_key: int | None = None,
) -> tuple[set[int], str, float]:
    """Identify the 7-note diatonic major/natural-minor scale using standard 12-key template matching."""
    if vocal_key is not None:
        vk = int(vocal_key)
        if vk == 12:
            return set(range(12)), "半音阶", 0.0
        if 0 <= vk <= 11:
            pcs = set(((_MAJOR_SCALE_OFFSETS + vk) % 12).tolist())
            return pcs, f"{_KEY_NAMES[vk]}大调/{_KEY_NAMES[(vk + 9) % 12]}小调", 1.0

    hist = np.zeros(12, dtype=np.float64)
    if ref_notes and len(ref_notes) >= 12:
        for _, _, dur_s, pc_c in ref_notes:
            hist[int(round(pc_c / 100.0)) % 12] += max(0.05, float(dur_s))
    else:
        valid_ref = aligned_ref_midi[np.isfinite(aligned_ref_midi)]
        if len(valid_ref) >= 20:
            hist = np.bincount(np.rint(valid_ref).astype(int) % 12, minlength=12).astype(np.float64)

    total = float(hist.sum())
    if total <= 0.0:
        return set(range(12)), "未知", 0.0

    best_k, best_ratio = 0, -1.0
    for k in range(12):
        ratio = float(hist[(_MAJOR_SCALE_OFFSETS + k) % 12].sum()) / total
        if ratio > best_ratio:
            best_ratio = ratio
            best_k = k
    pcs = set(((_MAJOR_SCALE_OFFSETS + best_k) % 12).tolist())
    label = f"{_KEY_NAMES[best_k]}大调/{_KEY_NAMES[(best_k + 9) % 12]}小调"
    return pcs, label, best_ratio


def selected_note_times(archive, spans, t_start):
    """Map source-time ARA notes to the selection, excluding partial/ambiguous notes."""
    times = {}
    for source in sorted({s["source_name"] for s in spans}):
        parts = [s for s in spans if s["source_name"] == source]
        sources = [k for k, (cn, _) in archive.obj_meta.items()
                   if cn == "MUAraAudioSource" and archive.has_field(k, "persistentID")
                   and Path(archive.read_gnstring(archive.get(k, "persistentID"))).name.casefold()
                   == source.casefold()]
        if len(sources) != 1:
            raise ValueError(f"Melodyne 音源未就绪或有同名冲突，未写入 {source}")
        oids = archive.elements(source)
        if not oids:
            raise ValueError(f"未识别到音符，未写入 {source}")
        for oid in oids:
            start = float(archive.get(oid, "startTime"))
            length = float(archive.get(oid, "duration"))
            for s in parts:
                rate = s["playrate"]
                t0 = s["pos"] + (start - s["soffs"]) / rate
                t1 = t0 + length / rate
                if t0 < s["left"] - 1e-7 or t1 > s["right"] + 1e-7:
                    continue
                if oid in times:
                    raise ValueError("同一音符被多处重复使用，无法独立修音，已保留工程")
                # Existing manual edits must survive a second pass.
                if s.get("existing_fx"):
                    if abs(archive.get(oid, "pitchCenter") - archive.source_pitch_center(oid)) > 0.01:
                        continue
                    if any(archive.has_field(oid, k) and abs(archive.get(oid, k) - 1) > 1e-5
                           for k in ("pitchDriftFactor", "pitchModulationFactor")):
                        continue
                    if archive.has_field(oid, "noteRealization"):
                        nr = archive.get(oid, "noteRealization")
                        if nr in archive.obj_meta and any(archive.has_field(nr, k) and archive.get(nr, k)
                                for k in ("pitchWasSetManually", "pitchDriftWasSetManually",
                                          "pitchModulationWasSetManually", "timeWasSetManually")):
                            continue
                times[oid] = (t0 - t_start, t1 - t0, 100.0 * s["item_pitch"])
    if not times:
        raise ValueError("选区内没有可安全修改的完整音符，已有修音保持不变")
    return times


def apply_imitation_to_melodyne_archive(
    archive: MelodyneArchive,
    T: np.ndarray,
    aligned_ref_midi: np.ndarray,
    trust: np.ndarray,
    *,
    t_start: float = 0.0,
    strength: float = 0.90,
    vocal_key: int | None = None,
    source_name: str | None = None,
    target_spans: list[dict] | None = None,
    ref_notes: list[tuple[float, float, float, float]] | None = None,
    ref_melodyne: dict | None = None,
    ref_semitones: float = 0.0,
) -> dict:
    """Apply reference-guided note corrections to the Melodyne 5 archive."""
    mapped = selected_note_times(archive, target_spans, t_start) if target_spans is not None else {}
    elems = sorted(mapped, key=mapped.get) if mapped else archive.elements(source_name=source_name)
    if not elems:
        hint = f"（源音频：{source_name}）" if source_name else ""
        raise ValueError(f"Melodyne 5 未检测到目标音符块{hint}，可能分析尚未完成")

    # Detect whether Melodyne stored startTime in project coordinates (t_start..) or source coordinates (0..).
    min_st = min(float(archive.get(oid, "startTime")) for oid in elems)
    time_base = t_start if (t_start > 0.5 and min_st >= t_start - 0.5) else 0.0

    def note_info(oid):
        if mapped:
            return mapped[oid]
        return float(archive.get(oid, "startTime")) - time_base, float(archive.get(oid, "duration")), 0.

    # Prefer explicit note data for key detection.
    if ref_notes is None and ref_melodyne and ref_melodyne.get("items"):
        dur_span = float(T[-1]) + 0.5 if len(T) else 600.0
        rpp_ref = Path(ref_melodyne["rpp"]) if ref_melodyne.get("rpp") else None
        # First try reading directly from the current archive (same-project inplace case);
        # if empty (standalone tab case), fall back to reading from the saved ref RPP file.
        ref_notes = extract_reference_notes_from_melodyne(
            None,
            ref_melodyne["items"],
            t_start=t_start,
            duration=dur_span,
            ref_semitones=ref_semitones,
            archive=archive,
        )
        if not ref_notes and rpp_ref and rpp_ref.is_file():
            ref_notes = extract_reference_notes_from_melodyne(
                rpp_ref,
                ref_melodyne["items"],
                t_start=t_start,
                duration=dur_span,
                ref_semitones=ref_semitones,
                archive=None,
            )

    # Standard 12-key diatonic scale detection (replaces naive top-7 histogram that let glide noise in!).
    scale_pcs, detected_key, key_fit_ratio = _detect_diatonic_scale(
        aligned_ref_midi, ref_notes=ref_notes, vocal_key=vocal_key
    )
    use_scale_guard = (vocal_key != 12) and (len(scale_pcs) < 12) and (key_fit_ratio >= 0.85)
    eff_strength = float(np.clip(strength, 0.0, 1.0))

    drift_factor = round(max(0.20, 1.0 - 0.72 * eff_strength), 3)

    edited_ref = 0
    edited_scale = 0
    skipped = 0
    shifts_cents: list[float] = []

    for oid in elems:
        st_rel, dur, pitch_shift = note_info(oid)
        src_pc = archive.source_pitch_center(oid) + pitch_shift
        if dur < 0.035 or src_pc < 3200.0 or src_pc > 9600.0 or not math.isfinite(src_pc):
            skipped += 1
            continue

        pad = min(0.06, dur * 0.2)
        lo_t = st_rel + pad
        hi_t = st_rel + dur - pad
        i0 = int(np.searchsorted(T, lo_t))
        i1 = int(np.searchsorted(T, hi_t))
        if i1 <= i0:
            i0 = int(np.clip(np.searchsorted(T, st_rel + dur * 0.5), 0, len(T) - 1))
            i1 = min(len(T), i0 + 1)

        seg_trust = trust[i0:i1]
        seg_ref = aligned_ref_midi[i0:i1]
        good = seg_trust & np.isfinite(seg_ref)

        src_midi = src_pc / 100.0
        target_pc: float | None = None

        if int(good.sum()) >= max(3, int((i1 - i0) * 0.22)):
            ref_med = float(np.median(seg_ref[good]))
            # Fold octave to keep singer's own register.
            ref_med += 12.0 * round((src_midi - ref_med) / 12.0)
            target_semi = int(round(ref_med))
            if use_scale_guard and (target_semi % 12) not in scale_pcs:
                ov_r = float(good.sum()) / max(1, i1 - i0)
                if not (ov_r >= 0.65 and abs(ref_med - target_semi) <= 0.20 and abs(ref_med * 100.0 - src_pc) <= 120.0):
                    cands = [c for c in range(target_semi - 2, target_semi + 3) if (c % 12) in scale_pcs]
                    if cands:
                        target_semi = min(cands, key=lambda c: abs(c - ref_med) + 0.35 * abs(c - src_midi))
            target_semi_pc = target_semi * 100.0
            delta = target_semi_pc - src_pc
            if abs(delta) <= 450.0:
                target_pc = src_pc + delta * eff_strength
                edited_ref += 1
        else:
            # Gentle scale snap for solo / ad-lib notes without reference backing.
            nearest_semi = int(round(src_midi))
            if (nearest_semi % 12) in scale_pcs:
                delta = nearest_semi * 100.0 - src_pc
                if abs(delta) <= 75.0:
                    target_pc = src_pc + delta * (eff_strength * 0.65)
                    edited_scale += 1
            elif use_scale_guard:
                cands = [c for c in range(nearest_semi - 1, nearest_semi + 2) if (c % 12) in scale_pcs]
                if cands:
                    best_c = min(cands, key=lambda c: abs(c * 100.0 - src_pc))
                    delta = best_c * 100.0 - src_pc
                    if abs(delta) <= 110.0:
                        target_pc = src_pc + delta * (eff_strength * 0.65)
                        edited_scale += 1

        if target_pc is not None and abs(target_pc - src_pc) >= 2.0:
            archive.set_note_pitch(oid, target_pc - pitch_shift, drift_factor=drift_factor)
            shifts_cents.append(abs(target_pc - src_pc))
        else:
            skipped += 1

    return {
        "detected_key": detected_key,
        "key_fit_ratio": round(key_fit_ratio, 3),
        "melodyne_total_notes": len(elems),
        "melodyne_ref_edited": edited_ref,
        "melodyne_scale_edited": edited_scale,
        "melodyne_skipped": skipped,
        "drift_factor": drift_factor,
        "median_shift_cents": round(float(np.median(shifts_cents)), 1) if shifts_cents else 0.0,
        "p95_shift_cents": round(float(np.percentile(shifts_cents, 95)), 1) if shifts_cents else 0.0,
    }


def _midi_to_note_name(cents: float) -> str:
    names = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")
    semi = int(round(cents / 100.0))
    rem = cents - semi * 100.0
    octave = semi // 12 - 1
    return f"{names[semi % 12]}{octave}({rem:+.0f}c)"


def inspect_rpp_cli() -> None:
    import argparse
    import csv

    cli = argparse.ArgumentParser(description="查看 REAPER .rpp 工程中 Melodyne 5 的 ARA 修音数据")
    cli.add_argument("rpp", type=Path, help="REAPER .rpp 工程路径")
    cli.add_argument("--source", help="按音频文件名关键字筛选（留空显示全部轨道）")
    cli.add_argument("--only-edited", action="store_true", help="只显示被修改过的音符")
    cli.add_argument("--limit", type=int, default=30, help="终端最多显示多少条音符（默认 30）")
    cli.add_argument("--csv", type=Path, help="导出全部音符到 CSV（可用 Excel 打开）")
    args = cli.parse_args()

    txt = args.rpp.read_text(encoding="utf-8-sig", errors="replace")
    m, arch = extract_ara_from_rpp(txt)
    print(f"工程: {args.rpp}")
    print(f"ARA 区块: 行号≈{txt[:m.start()].count(chr(10)) + 1}, Base64 字符数={len(m.group(2)):,}, 解压后={len(arch.dec):,} 字节")
    print("\n--- Melodyne 管理的音频源 (MUAraAudioSource) ---")
    src_map: dict[int, str] = {}
    for s_oid, (cn, _) in arch.obj_meta.items():
        if cn == "MUAraAudioSource":
            pid = arch.read_gnstring(arch.get(s_oid, "persistentID")) if arch.has_field(s_oid, "persistentID") else ""
            cas = arch.get(s_oid, "customAudioSource") if arch.has_field(s_oid, "customAudioSource") else -1
            sr = arch.get(s_oid, "modelSampleRate") if arch.has_field(s_oid, "modelSampleRate") else 0
            cnt = arch.get(s_oid, "modelSampleCount") if arch.has_field(s_oid, "modelSampleCount") else 0
            src_map[cas] = Path(pid).name if pid else f"source_{s_oid}"
            print(f"  [ID={s_oid}] {src_map[cas]}  ({cnt / sr:.1f}s @ {int(sr)}Hz)" if sr else f"  [ID={s_oid}] {pid}")

    oids = arch.elements(source_name=args.source)
    rows = []
    for oid in oids:
        st_s = float(arch.get(oid, "startTime"))
        dur_s = float(arch.get(oid, "duration"))
        src_pc = arch.source_pitch_center(oid)
        cur_pc = float(arch.get(oid, "pitchCenter"))
        diff_c = cur_pc - src_pc
        drift = float(arch.get(oid, "pitchDriftFactor")) if arch.has_field(oid, "pitchDriftFactor") else 1.0
        mod = float(arch.get(oid, "pitchModulationFactor")) if arch.has_field(oid, "pitchModulationFactor") else 1.0
        formant = float(arch.get(oid, "formantOffset")) if arch.has_field(oid, "formantOffset") else 0.0
        nr = arch.get(oid, "noteRealization") if arch.has_field(oid, "noteRealization") else -1
        manual = int(arch.get(nr, "pitchWasSetManually")) if nr in arch.obj_meta and arch.has_field(nr, "pitchWasSetManually") else 0
        edited = abs(diff_c) >= 1.0 or abs(drift - 1.0) >= 0.01 or abs(mod - 1.0) >= 0.01 or abs(formant) >= 1.0 or manual == 1
        if args.only_edited and not edited:
            continue
        src_label = ""
        try:
            pac = arch.get(oid, "principalAudioComponent")
            asc = arch.get(pac, "audioSourceComponent")
            asi = arch.get(asc, "audioSourceItem")
            asd = arch.get(asi, "audioSourceDescription")
            src_label = src_map.get(arch.get(asd, "audioSource"), "")
        except Exception:
            pass
        rows.append((src_label, st_s, dur_s, src_pc, cur_pc, diff_c, drift, mod, formant, manual))

    print(f"\n--- 音符列表 (共 {len(rows)} 条{'，仅显示前 ' + str(args.limit) + ' 条' if len(rows) > args.limit else ''}) ---")
    print(f"{'时间(s)':>8} {'时长':>6}  {'修前音高':<13} {'修后音高':<13} {'差值(音分)':>9}  {'漂移':>5} {'颤音':>5} {'手修':>3}  素材")
    for r_row in rows[: args.limit]:
        src_label, st_s, dur_s, src_pc, cur_pc, diff_c, drift, mod, formant, manual = r_row
        print(
            f"{st_s:8.3f} {dur_s:6.3f}  {_midi_to_note_name(src_pc):<13} {_midi_to_note_name(cur_pc):<13} "
            f"{diff_c:+9.1f}  {drift:5.2f} {mod:5.2f}   {manual}  {src_label}"
        )

    if args.csv:
        args.csv.parent.mkdir(parents=True, exist_ok=True)
        with args.csv.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["音频源", "起点秒", "时长秒", "修前音分(MIDI*100)", "修后音分(MIDI*100)", "修正音分", "修前音名", "修后音名", "漂移(drift)", "颤音(mod)", "共振峰", "是否手修"])
            for src_label, st_s, dur_s, src_pc, cur_pc, diff_c, drift, mod, formant, manual in rows:
                w.writerow([src_label, round(st_s, 4), round(dur_s, 4), round(src_pc, 2), round(cur_pc, 2), round(diff_c, 2), _midi_to_note_name(src_pc), _midi_to_note_name(cur_pc), round(drift, 3), round(mod, 3), round(formant, 2), manual])
        print(f"\n已导出 CSV：{args.csv.resolve()}")


if __name__ == "__main__":
    inspect_rpp_cli()
