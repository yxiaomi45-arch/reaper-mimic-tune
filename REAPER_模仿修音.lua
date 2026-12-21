-- @description 模仿修音（独立窗口 · 选择片段模式 · 支持 Melodyne 5 / OpenTune 可编辑工程与新轨输出）
-- @version 1.0.0
-- @about 根据参考人声修正音高。先备份工程，再运行脚本。

local r = reaper
local TITLE = "模仿修音 · 公开版"
local EXT_SECTION = "ReaperMimicTunePublic"
local BACKEND_DIR = assert(({r.get_action_context()})[2]:match("^(.*)[/\\]"), "请通过 REAPER 动作列表加载")
local PYTHONW = BACKEND_DIR .. [[\.venv\Scripts\pythonw.exe]]
local PYTHON_FALLBACK = BACKEND_DIR .. [[\.venv\Scripts\python.exe]]

local BACKEND_SCRIPT = BACKEND_DIR .. [[\mimic_tune.py]]
local WORK_ROOT = BACKEND_DIR .. [[\.mimic_work]]
local FALLBACK_OUT = BACKEND_DIR .. [[\output]]
local EXPORT_SR = 48000

local MODES = {
  { id = "melodyne_inplace", short = "Melodyne模仿",   label = "Melodyne 5 原片段事件 FX（推荐 · 不建轨，不静音）",    uses_key = true,  is_edit = false, has_rpp = false, is_inplace = true,  color = 0xE07A35 },
  { id = "melodyne_wav",     short = "Melodyne渲染",   label = "Melodyne 5 新轨WAV + 可编辑备份（烘出WAV，保留可编辑工程）",   uses_key = true,  is_edit = false, has_rpp = true,  is_inplace = false, color = 0xD96B27 },
  { id = "melodyne_edit",    short = "Melodyne可编辑", label = "Melodyne 5 独立可编辑工程（在新标签页微调）",                uses_key = true,  is_edit = true,  has_rpp = true,  is_inplace = false, color = 0xC96E2E },
  { id = "opentune_edit",    short = "OpenTune可编辑", label = "OpenTune 可编辑工程 · 模仿修音（零键鼠直写，新标签页微调）", uses_key = false, is_edit = true,  has_rpp = true,  is_inplace = false, color = 0x7BA63B },
  { id = "imitate_opentune", short = "OpenTune模仿",   label = "OpenTune WAV · 深度模仿修音（渲染到当前工程新轨道）",         uses_key = false, is_edit = false, has_rpp = false, is_inplace = false, color = 0x6C9A3B },
}

local KEY_OPTIONS = {
  { val = -1, label = "自动（参考轨）" },
  { val = 0,  label = "C 大调" },
  { val = 1,  label = "C# / Db 大调" },
  { val = 2,  label = "D 大调" },
  { val = 3,  label = "Eb 大调" },
  { val = 4,  label = "E 大调" },
  { val = 5,  label = "F 大调" },
  { val = 6,  label = "F# / Gb 大调" },
  { val = 7,  label = "G 大调" },
  { val = 8,  label = "Ab 大调" },
  { val = 9,  label = "A 大调" },
  { val = 10, label = "Bb 大调" },
  { val = 11, label = "B 大调" },
  { val = 12, label = "半音阶（不限调）" },
}

local STRENGTH_PRESETS = { 0.60, 0.75, 0.85, 0.90, 0.95, 1.00 }

-- ---------- Minimal UTF-8 safe JSON encoder & decoder ----------

local function json_escape(str)
  return (tostring(str):gsub('[\\"\0-\31]', function(c)
    local b = c:byte()
    if c == "\\" then return "\\\\"
    elseif c == '"' then return '\\"'
    elseif b == 8 then return "\\b"
    elseif b == 9 then return "\\t"
    elseif b == 10 then return "\\n"
    elseif b == 12 then return "\\f"
    elseif b == 13 then return "\\r"
    else return string.format("\\u%04x", b) end
  end))
end

local function is_array(t)
  local count = 0
  for k in pairs(t) do
    if type(k) ~= "number" or k < 1 or math.floor(k) ~= k then return false end
    count = count + 1
  end
  for i = 1, count do
    if t[i] == nil then return false end
  end
  return true
end

local function json_encode(val)
  local tv = type(val)
  if val == nil then return "null"
  elseif tv == "boolean" then return val and "true" or "false"
  elseif tv == "number" then
    if val ~= val or val == math.huge or val == -math.huge then return "0" end
    return string.format("%.17g", val)
  elseif tv == "string" then
    return '"' .. json_escape(val) .. '"'
  elseif tv == "table" then
    if is_array(val) then
      local out = {}
      for i = 1, #val do out[i] = json_encode(val[i]) end
      return "[" .. table.concat(out, ",") .. "]"
    else
      local out = {}
      for k, v in pairs(val) do
        out[#out + 1] = '"' .. json_escape(k) .. '":' .. json_encode(v)
      end
      return "{" .. table.concat(out, ",") .. "}"
    end
  end
  return "null"
end

local function json_decode(str)
  if type(str) ~= "string" or str == "" then return nil end
  local pos, len = 1, #str
  local function skip_ws()
    while pos <= len do
      local c = str:byte(pos)
      if c == 32 or c == 9 or c == 10 or c == 13 then pos = pos + 1 else break end
    end
  end
  local parse_val
  local function parse_str()
    pos = pos + 1 -- skip opening "
    local buf = {}
    while pos <= len do
      local c = str:sub(pos, pos)
      if c == '"' then
        pos = pos + 1
        return table.concat(buf)
      elseif c == "\\" then
        pos = pos + 1
        local esc = str:sub(pos, pos)
        if esc == '"' or esc == "\\" or esc == "/" then buf[#buf + 1] = esc; pos = pos + 1
        elseif esc == "b" then buf[#buf + 1] = "\b"; pos = pos + 1
        elseif esc == "f" then buf[#buf + 1] = "\f"; pos = pos + 1
        elseif esc == "n" then buf[#buf + 1] = "\n"; pos = pos + 1
        elseif esc == "r" then buf[#buf + 1] = "\r"; pos = pos + 1
        elseif esc == "t" then buf[#buf + 1] = "\t"; pos = pos + 1
        elseif esc == "u" then
          local hex = str:sub(pos + 1, pos + 4)
          local code = tonumber(hex, 16)
          pos = pos + 5
          if code then
            if code >= 0xD800 and code <= 0xDBFF and str:sub(pos, pos + 1) == "\\u" then
              local hex2 = str:sub(pos + 2, pos + 5)
              local code2 = tonumber(hex2, 16)
              if code2 and code2 >= 0xDC00 and code2 <= 0xDFFF then
                code = 0x10000 + ((code - 0xD800) << 10) + (code2 - 0xDC00)
                pos = pos + 6
              end
            end
            buf[#buf + 1] = utf8.char(code)
          end
        else
          buf[#buf + 1] = esc; pos = pos + 1
        end
      else
        buf[#buf + 1] = c; pos = pos + 1
      end
    end
    return nil
  end
  local function parse_num()
    local s, e = str:find("^-?%d+%.?%d*[eE]?[+-]?%d*", pos)
    if not s then return nil end
    pos = e + 1
    return tonumber(str:sub(s, e))
  end
  local function parse_arr()
    pos = pos + 1
    local arr = {}
    skip_ws()
    if str:sub(pos, pos) == "]" then pos = pos + 1; return arr end
    while pos <= len do
      arr[#arr + 1] = parse_val()
      skip_ws()
      local c = str:sub(pos, pos)
      if c == "," then pos = pos + 1; skip_ws()
      elseif c == "]" then pos = pos + 1; return arr
      else return nil end
    end
    return nil
  end
  local function parse_obj()
    pos = pos + 1
    local obj = {}
    skip_ws()
    if str:sub(pos, pos) == "}" then pos = pos + 1; return obj end
    while pos <= len do
      skip_ws()
      if str:sub(pos, pos) ~= '"' then return nil end
      local k = parse_str()
      skip_ws()
      if str:sub(pos, pos) ~= ":" then return nil end
      pos = pos + 1
      skip_ws()
      obj[k] = parse_val()
      skip_ws()
      local c = str:sub(pos, pos)
      if c == "," then pos = pos + 1
      elseif c == "}" then pos = pos + 1; return obj
      else return nil end
    end
    return nil
  end
  parse_val = function()
    skip_ws()
    local c = str:sub(pos, pos)
    if c == '"' then return parse_str()
    elseif c == "{" then return parse_obj()
    elseif c == "[" then return parse_arr()
    elseif str:sub(pos, pos + 3) == "true" then pos = pos + 4; return true
    elseif str:sub(pos, pos + 4) == "false" then pos = pos + 5; return false
    elseif str:sub(pos, pos + 3) == "null" then pos = pos + 4; return nil
    else return parse_num() end
  end
  local ok, res = pcall(parse_val)
  if ok then return res end
  return nil
end

-- ---------- File & utility helpers ----------

local function uid()
  return (r.genGuid():gsub("[^%x]", "")):lower():sub(1, 12)
end

local function read_text(path)
  local f = io.open(path, "rb")
  if not f then return nil end
  local data = f:read("*a")
  f:close()
  return data
end

local function write_text(path, content)
  local f = assert(io.open(path, "wb"), "无法写入文件：" .. path)
  assert(f:write(content))
  assert(f:close())
end

local function sanitize_filename(name)
  local clean = tostring(name or "Vocal"):gsub('[\\/:*?"<>|%c]+', "_"):gsub("^%s+", ""):gsub("%s+$", "")
  clean = clean:gsub("[%. ]+$", "")
  if clean == "" then clean = "Vocal" end
  return clean
end

local function time_label(seconds)
  local total = math.floor(math.abs(seconds) * 1000 + 0.5)
  return string.format("%s%02d:%02d.%03d", seconds < 0 and "-" or "",
    total // 60000, (total // 1000) % 60, total % 1000)
end

local function dur_label(seconds)
  local s = math.max(0, math.floor(seconds + 0.5))
  if s >= 60 then
    return string.format("%d:%02d", s // 60, s % 60)
  end
  return string.format("%.1fs", seconds)
end

local function find_python()
  if r.file_exists(PYTHONW) then return PYTHONW end
  if r.file_exists(PYTHON_FALLBACK) then return PYTHON_FALLBACK end
  return nil
end

local function get_mode_info(mode_id)
  for _, m in ipairs(MODES) do
    if m.id == mode_id then return m end
  end
  return MODES[1]
end

local function get_key_label(val)
  for _, k in ipairs(KEY_OPTIONS) do
    if k.val == val then return k.label end
  end
  return KEY_OPTIONS[1].label
end

local function choose_output_rpp(proj, track_name, mode_short)
  local _, proj_file = r.EnumProjects(-1, "")
  local base_dir
  if proj_file and proj_file ~= "" then
    base_dir = proj_file:match("^(.*)[/\\]") or FALLBACK_OUT
  else
    base_dir = FALLBACK_OUT
  end
  base_dir = base_dir:gsub("[/\\]+$", "")
  r.RecursiveCreateDirectory(base_dir, 0)
  local stem = sanitize_filename(track_name) .. "_" .. sanitize_filename(mode_short)
  for idx = 1, 999 do
    local candidate = string.format("%s\\%s_%02d.rpp", base_dir, stem, idx)
    if not r.file_exists(candidate) then
      return candidate
    end
  end
  return string.format("%s\\%s_%s.rpp", base_dir, stem, uid())
end

local function choose_output_wav(proj, track_name, mode_short)
  local _, proj_file = r.EnumProjects(-1, "")
  local base_dir
  if proj_file and proj_file ~= "" then
    local proj_media = r.GetProjectPathEx(proj)
    if proj_media and proj_media ~= "" then
      base_dir = proj_media
    else
      base_dir = proj_file:match("^(.*)[/\\]") .. "\\Media"
    end
  else
    base_dir = FALLBACK_OUT
  end
  base_dir = base_dir:gsub("[/\\]+$", "")
  r.RecursiveCreateDirectory(base_dir, 0)
  local stem = sanitize_filename(track_name) .. "_" .. sanitize_filename(mode_short)
  for idx = 1, 999 do
    local candidate = string.format("%s\\%s_%02d.wav", base_dir, stem, idx)
    if not r.file_exists(candidate) then
      return candidate
    end
  end
  return string.format("%s\\%s_%s.wav", base_dir, stem, uid())
end

-- ---------- Project & track scanning ----------

local function take_has_melodyne(take)
  local cnt = r.TakeFX_GetCount(take)
  for i = 0, cnt - 1 do
    if r.TakeFX_GetEnabled(take, i) and not r.TakeFX_GetOffline(take, i) then
      local _, fxname = r.TakeFX_GetFXName(take, i)
      if (fxname or ""):lower():find("melodyne", 1, true) then
        return true
      end
    end
  end
  return false
end

local function track_has_melodyne(track)
  local cnt = r.TrackFX_GetCount(track)
  for i = 0, cnt - 1 do
    if r.TrackFX_GetEnabled(track, i) and not r.TrackFX_GetOffline(track, i) then
      local _, fxname = r.TrackFX_GetFXName(track, i)
      if (fxname or ""):lower():find("melodyne", 1, true) then
        return true
      end
    end
  end
  return false
end

local function collect_track_items(track)
  local items, active_items, by_guid = {}, {}, {}
  local min_pos, max_end = math.huge, -math.huge
  local max_ch = 1
  local tr_has_mel = track_has_melodyne(track)
  local any_mel = tr_has_mel
  for i = 0, r.CountTrackMediaItems(track) - 1 do
    local item = r.GetTrackMediaItem(track, i)
    local take = r.GetActiveTake(item)
    if take and not r.TakeIsMIDI(take) then
      local src = r.GetMediaItemTake_Source(take)
      local ch = src and r.GetMediaSourceNumChannels(src) or 0
      if ch >= 1 then
        local pos = r.GetMediaItemInfo_Value(item, "D_POSITION")
        local len = r.GetMediaItemInfo_Value(item, "D_LENGTH")
        if len > 0.005 then
          local muted = r.GetMediaItemInfo_Value(item, "B_MUTE") ~= 0
          local fadein = math.max(
            r.GetMediaItemInfo_Value(item, "D_FADEINLEN"),
            r.GetMediaItemInfo_Value(item, "D_FADEINLEN_AUTO")
          )
          local fadeout = math.max(
            r.GetMediaItemInfo_Value(item, "D_FADEOUTLEN"),
            r.GetMediaItemInfo_Value(item, "D_FADEOUTLEN_AUTO")
          )
          local has_mel = tr_has_mel or take_has_melodyne(take)
          if has_mel then any_mel = true end
          local full_src = r.GetMediaSourceFileName(src) or ""
          local src_name = full_src:match("([^/\\]+)$") or full_src
          local take_name = r.GetTakeName(take) or ""
          if take_name == "" then take_name = src_name ~= "" and src_name or "未命名片段" end
          local _, item_guid = r.GetSetMediaItemInfo_String(item, "GUID", "", false)
          local rec = {
            id = item_guid,
            item = item,
            take = take,
            pos = pos,
            len = len,
            ch = math.min(ch, 2),
            vol = r.GetMediaItemInfo_Value(item, "D_VOL") * r.GetMediaItemTakeInfo_Value(take, "D_VOL"),
            fadein = fadein,
            fadeout = fadeout,
            fadein_shape = math.floor(r.GetMediaItemInfo_Value(item, "C_FADEINSHAPE") + 0.5),
            fadeout_shape = math.floor(r.GetMediaItemInfo_Value(item, "C_FADEOUTSHAPE") + 0.5),
            soffs = r.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS"),
            playrate = r.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE"),
            item_pitch = r.GetMediaItemTakeInfo_Value(take, "D_PITCH"),
            has_melodyne = has_mel,
            muted = muted,
            source_name = src_name,
            take_name = take_name,
            label = string.format(
              "%s  %s (%s)%s%s",
              time_label(pos),
              take_name,
              dur_label(len),
              has_mel and " · Melodyne" or "",
              muted and " · 静音" or ""
            ),
          }
          items[#items + 1] = rec
          by_guid[item_guid] = rec
          if not muted then
            active_items[#active_items + 1] = rec
            if pos < min_pos then min_pos = pos end
            if pos + len > max_end then max_end = pos + len end
          end
          if ch > max_ch then max_ch = math.min(ch, 2) end
        end
      end
    end
  end
  table.sort(items, function(a, b) return a.pos < b.pos end)
  table.sort(active_items, function(a, b) return a.pos < b.pos end)
  if #active_items == 0 and #items > 0 then
    min_pos, max_end = items[1].pos, items[#items].pos + items[#items].len
  end
  return items, active_items, by_guid, min_pos, max_end, max_ch, any_mel
end

local function track_has_pitch_fx(track)
  local cnt = r.TrackFX_GetCount(track)
  for i = 0, cnt - 1 do
    if r.TrackFX_GetEnabled(track, i) and not r.TrackFX_GetOffline(track, i) then
      local _, fxname = r.TrackFX_GetFXName(track, i)
      local low = (fxname or ""):lower()
      if low:find("soundshifter", 1, true) or low:find("reapitch", 1, true) then
        return fxname
      end
    end
  end
  return nil
end

local function reference_priority(name)
  local low = (name or ""):lower():gsub("^%s+", ""):gsub("%s+$", "")
  -- Never auto-select full-mix track "A" or backing tracks as vocal reference!
  if low == "a"
    or low:find("instrumental", 1, true) ~= nil
    or name:find("伴奏", 1, true) ~= nil
    or low == "music"
    or low == "bgm"
  then
    return 0
  end
  if low:find("vocals", 1, true) ~= nil or name:find("分离原唱", 1, true) ~= nil then
    return 100
  end
  if name:find("参考", 1, true) ~= nil or name:find("领唱", 1, true) ~= nil or low:find("guide", 1, true) ~= nil then
    return 80
  end
  if name:find("原唱", 1, true) ~= nil then
    return 40
  end
  return 0
end

local function is_likely_reference_name(name)
  return reference_priority(name) > 0
end

local function is_likely_full_mix_track(entry)
  if not entry then return false end
  local low = (entry.name or ""):lower():gsub("^%s+", ""):gsub("%s+$", "")
  return low == "a"
    or low:find("instrumental", 1, true) ~= nil
    or (entry.name or ""):find("伴奏", 1, true) ~= nil
    or low == "music"
    or low == "bgm"
end

-- ---------- State ----------

local function new_role()
  return { track = nil, scope = "clips", clip_guids = {} }
end

local ui = {
  project = nil,
  revision = -1,
  tracks = {},
  tracks_by_guid = {},
  ref = new_role(),
  target = new_role(),
  mode = r.GetExtState(EXT_SECTION, "mode"),
  strength = tonumber(r.GetExtState(EXT_SECTION, "strength")) or 0.90,
  ref_shift = 0,
  vocal_key = -1,
  use_range = false,
  mute_source = r.GetExtState(EXT_SECTION, "mute_source") == "1",
  status = "请选择「参考片段」与「待修片段」（支持点“取选中片段”），点击开始模仿修音。",
  detail = nil,
  status_kind = "normal", -- normal | accent | error
  job = nil,
  last_rpp = nil,
  mouse_down = false,
  clicked = false,
  initialized_selection = false,
}

do
  local valid = false
  for _, m in ipairs(MODES) do
    if m.id == ui.mode then valid = true; break end
  end
  if not valid then
    ui.mode = "melodyne_inplace"
  end
end

local function save_prefs()
  r.SetExtState(EXT_SECTION, "mode", ui.mode, true)
  r.SetExtState(EXT_SECTION, "strength", string.format("%.2f", ui.strength), true)
  r.SetExtState(EXT_SECTION, "mute_source", ui.mute_source and "1" or "0", true)
end

local function set_status(msg, detail, kind)
  ui.status = msg
  ui.detail = detail
  ui.status_kind = kind or "normal"
end

local function open_editable_rpp_tab(rpp_path)
  if not rpp_path or not r.file_exists(rpp_path) then
    set_status("未找到可编辑工程文件：" .. tostring(rpp_path), nil, "error")
    return false
  end
  r.Main_OnCommand(40859, 0) -- New project tab
  r.Main_openProject("noprompt:" .. rpp_path)
  local p = r.EnumProjects(-1, "")
  local tr = r.GetTrack(p, 0)
  if tr then
    r.SetOnlyTrackSelected(tr)
    local it = r.GetTrackMediaItem(tr, 0)
    local tk = it and r.GetActiveTake(it)
    if tk and r.TakeFX_GetCount(tk) > 0 then
      r.SetMediaItemSelected(it, true)
      r.TakeFX_Show(tk, 0, 3) -- Open Take FX (Melodyne) floating window automatically
    elseif r.TrackFX_GetCount(tr) > 0 then
      r.TrackFX_Show(tr, 0, 3) -- Open Track FX (OpenTune) floating window automatically
    end
  end
  return true
end

local function time_range()
  if not ui.use_range then return nil, nil end
  local a, b = r.GetSet_LoopTimeRange2(ui.project, false, false, 0, 0, false)
  return a, b
end

local function items_bounds(items)
  local min_pos, max_end = math.huge, -math.huge
  local max_ch, any_mel = 1, false
  for _, it in ipairs(items) do
    if it.pos < min_pos then min_pos = it.pos end
    if it.pos + it.len > max_end then max_end = it.pos + it.len end
    if it.ch > max_ch then max_ch = it.ch end
    if it.has_melodyne then any_mel = true end
  end
  if min_pos == math.huge then return nil, nil, 1, false end
  return min_pos, max_end, max_ch, any_mel
end

local function role_resolved(role)
  local track = role and ui.tracks_by_guid[role.track] or nil
  if not track then
    return nil, {}, nil, nil, 1, false, "选择音频片段…"
  end
  if role.scope == "track" then
    local list = (#track.active_items > 0) and track.active_items or track.items
    local a, b, ch, mel = items_bounds(list)
    local lbl = string.format("整轨全部未静音片段 (%d 段 · %s–%s)", #list, a and time_label(a) or "00:00", b and time_label(b) or "00:00")
    return track, list, a, b, ch, mel, lbl
  end
  local list = {}
  local seen = {}
  for _, g in ipairs(role.clip_guids or {}) do
    local it = track.items_by_guid[g]
    if it and not seen[g] then
      seen[g] = true
      list[#list + 1] = it
    end
  end
  table.sort(list, function(a, b) return a.pos < b.pos end)
  if #list == 0 then
    return track, {}, nil, nil, track.channels, false, "选择音频片段…"
  end
  local a, b, ch, mel = items_bounds(list)
  local lbl
  if #list == 1 then
    lbl = list[1].label
  else
    lbl = string.format("已选 %d 段  %s – %s%s", #list, time_label(a), time_label(b), mel and " · Melodyne" or "")
  end
  return track, list, a, b, ch, mel, lbl
end

local function find_overlapping_guids(track, t0, t1)
  if not track or not t0 or not t1 or t1 <= t0 then return {} end
  local active_hits, all_hits = {}, {}
  for _, it in ipairs(track.items) do
    local ov = math.min(it.pos + it.len, t1) - math.max(it.pos, t0)
    if ov > 0.12 then
      all_hits[#all_hits + 1] = it.id
      if not it.muted then
        active_hits[#active_hits + 1] = it.id
      end
    end
  end
  return (#active_hits > 0) and active_hits or all_hits
end

local function roles_overlap(role_a, role_b)
  local _, _, a0, a1 = role_resolved(role_a)
  local _, _, b0, b1 = role_resolved(role_b)
  if not a0 or not b0 then return false end
  return math.min(a1, b1) - math.max(a0, b0) > 0.12
end

local function maybe_sync_partner_clips(changed_role, partner_role)
  if not partner_role.track or partner_role.scope == "track" then return false end
  local _, _, t0, t1 = role_resolved(changed_role)
  if not t0 or not t1 then return false end
  if roles_overlap(changed_role, partner_role) then return false end
  local p_track = ui.tracks_by_guid[partner_role.track]
  local hits = find_overlapping_guids(p_track, t0, t1)
  if #hits > 0 then
    partner_role.scope = "clips"
    partner_role.clip_guids = hits
    return true
  end
  return false
end

local function assign_role_track(role, other_role, track)
  role.track = track.id
  if other_role.track == track.id then
    other_role.track, other_role.scope, other_role.clip_guids = nil, "clips", {}
  end
  role.scope = "clips"
  role.clip_guids = {}
  -- Prefer matching the other role's time span if already chosen; otherwise auto-pick only if single clip.
  local _, _, ot0, ot1 = role_resolved(other_role)
  if ot0 and ot1 then
    local hits = find_overlapping_guids(track, ot0, ot1)
    if #hits > 0 then
      role.clip_guids = hits
      return
    end
  end
  if #track.items == 1 then
    role.clip_guids = { track.items[1].id }
  end
end

local function auto_pick_selection()
  local proj = ui.project

  -- 1) First priority: currently selected media items in REAPER arrange view!
  local sel_by_track, track_order = {}, {}
  for i = 0, r.CountSelectedMediaItems(proj) - 1 do
    local item = r.GetSelectedMediaItem(proj, i)
    local tr = r.GetMediaItem_Track(item)
    local t_guid = tr and r.GetTrackGUID(tr) or nil
    local entry = t_guid and ui.tracks_by_guid[t_guid] or nil
    if entry then
      local _, i_guid = r.GetSetMediaItemInfo_String(item, "GUID", "", false)
      if entry.items_by_guid[i_guid] then
        if not sel_by_track[t_guid] then
          sel_by_track[t_guid] = {}
          track_order[#track_order + 1] = entry
        end
        sel_by_track[t_guid][#sel_by_track[t_guid] + 1] = i_guid
      end
    end
  end

  if #track_order >= 2 then
    local e1, e2 = track_order[1], track_order[2]
    local ref_e, tgt_e = e1, e2
    if is_likely_reference_name(e2.name) and not is_likely_reference_name(e1.name) then
      ref_e, tgt_e = e2, e1
    end
    ui.ref = { track = ref_e.id, scope = "clips", clip_guids = sel_by_track[ref_e.id] }
    ui.target = { track = tgt_e.id, scope = "clips", clip_guids = sel_by_track[tgt_e.id] }
    return
  elseif #track_order == 1 then
    local e = track_order[1]
    local guids = sel_by_track[e.id]
    if is_likely_reference_name(e.name) then
      ui.ref = { track = e.id, scope = "clips", clip_guids = guids }
    else
      ui.target = { track = e.id, scope = "clips", clip_guids = guids }
      local _, _, t0, t1 = role_resolved(ui.target)
      local best_cand, best_hits, best_prio = nil, nil, 0
      for _, cand in ipairs(ui.tracks) do
        local prio = reference_priority(cand.name)
        if cand.id ~= e.id and prio > best_prio then
          local hits = find_overlapping_guids(cand, t0, t1)
          if #hits > 0 then
            best_cand, best_hits, best_prio = cand, hits, prio
          end
        end
      end
      if best_cand then
        ui.ref = { track = best_cand.id, scope = "clips", clip_guids = best_hits }
      end
    end
    return
  end

  -- 2) Fallback: selected tracks (never auto-merge multi-clip tracks silently!)
  local sel = {}
  for i = 0, r.CountSelectedTracks(proj) - 1 do
    local tr = r.GetSelectedTrack(proj, i)
    local guid = r.GetTrackGUID(tr)
    if ui.tracks_by_guid[guid] then
      sel[#sel + 1] = ui.tracks_by_guid[guid]
    end
  end

  if #sel >= 2 then
    local ref_e, tgt_e = sel[1], sel[2]
    if is_likely_reference_name(sel[2].name) and not is_likely_reference_name(sel[1].name) then
      ref_e, tgt_e = sel[2], sel[1]
    end
    assign_role_track(ui.ref, ui.target, ref_e)
    assign_role_track(ui.target, ui.ref, tgt_e)
    return
  end

  if #sel == 1 then
    if is_likely_reference_name(sel[1].name) then
      assign_role_track(ui.ref, ui.target, sel[1])
    else
      assign_role_track(ui.target, ui.ref, sel[1])
    end
  end

  if not ui.ref.track then
    local best_entry, best_prio = nil, 0
    for _, entry in ipairs(ui.tracks) do
      local prio = reference_priority(entry.name)
      if entry.id ~= ui.target.track and prio > best_prio then
        best_entry, best_prio = entry, prio
      end
    end
    if best_entry then
      assign_role_track(ui.ref, ui.target, best_entry)
    end
  end
end

local function refresh_project()
  local proj = r.EnumProjects(-1, "")
  local rev = r.GetProjectStateChangeCount(proj)
  if proj == ui.project and rev == ui.revision then return end
  local switched = proj ~= ui.project
  ui.project, ui.revision = proj, rev
  if switched then
    ui.ref, ui.target = new_role(), new_role()
    ui.initialized_selection = false
  end

  local tracks, by_guid = {}, {}
  for idx = 0, r.CountTracks(proj) - 1 do
    local tr = r.GetTrack(proj, idx)
    local _, name = r.GetTrackName(tr)
    local items, active_items, items_by_guid, min_pos, max_end, max_ch, has_mel = collect_track_items(tr)
    if #items > 0 then
      local display = (name and name ~= "") and name or ("轨道 " .. (idx + 1))
      local entry = {
        id = r.GetTrackGUID(tr),
        track = tr,
        index = idx,
        name = display,
        label = string.format("%d · %s", idx + 1, display),
        items = items,
        active_items = active_items,
        items_by_guid = items_by_guid,
        min_pos = min_pos,
        max_end = max_end,
        channels = max_ch,
        has_melodyne = has_mel,
        pitch_fx = track_has_pitch_fx(tr),
      }
      tracks[#tracks + 1] = entry
      by_guid[entry.id] = entry
    end
  end
  ui.tracks, ui.tracks_by_guid = tracks, by_guid

  for _, role in ipairs({ ui.ref, ui.target }) do
    local tr = role.track and by_guid[role.track] or nil
    if not tr then
      role.track, role.scope, role.clip_guids = nil, "clips", {}
    elseif role.scope == "clips" then
      local kept = {}
      for _, g in ipairs(role.clip_guids or {}) do
        if tr.items_by_guid[g] then kept[#kept + 1] = g end
      end
      role.clip_guids = kept
    end
  end

  if not ui.initialized_selection then
    ui.initialized_selection = true
    auto_pick_selection()
  end
end

local function pick_selected_clips(is_ref)
  refresh_project()
  local proj = ui.project
  local cnt = r.CountSelectedMediaItems(proj)
  if cnt < 1 then
    set_status("请先在编曲区选中 1 个或多个音频片段，再点「取选中片段」。", nil, "error")
    return
  end

  local by_track, order = {}, {}
  for i = 0, cnt - 1 do
    local item = r.GetSelectedMediaItem(proj, i)
    local tr = r.GetMediaItem_Track(item)
    local t_guid = tr and r.GetTrackGUID(tr) or nil
    local entry = t_guid and ui.tracks_by_guid[t_guid] or nil
    if entry then
      local _, i_guid = r.GetSetMediaItemInfo_String(item, "GUID", "", false)
      if entry.items_by_guid[i_guid] then
        if not by_track[t_guid] then
          by_track[t_guid] = {}
          order[#order + 1] = entry
        end
        by_track[t_guid][#by_track[t_guid] + 1] = i_guid
      end
    end
  end

  if #order == 0 then
    set_status("当前选中的对象中没有可读取的音频片段。", nil, "error")
    return
  end
  if #order > 1 then
    set_status("当前同时选中了多条轨道的片段，请只选中同一轨道内的片段再点「取选中片段」。", nil, "error")
    return
  end

  local entry = order[1]
  local guids = by_track[entry.id]
  local role = is_ref and ui.ref or ui.target
  local other = is_ref and ui.target or ui.ref
  role.track = entry.id
  role.scope = "clips"
  role.clip_guids = guids
  if other.track == entry.id then
    other.track, other.scope, other.clip_guids = nil, "clips", {}
  end
  local synced = maybe_sync_partner_clips(role, other)
  local role_name = is_ref and "参考片段" or "待修片段"
  if synced then
    set_status(
      string.format("已选定 %s（%d 段），并自动匹配同时间段的%s。", role_name, #guids, is_ref and "待修片段" or "参考片段"),
      nil,
      "normal"
    )
  else
    set_status(string.format("已选定 %s（%d 段），可开始模仿修音。", role_name, #guids), nil, "normal")
  end
end

-- ---------- Non-blocking audio export & Python job runner ----------

local PACK_128 = "<" .. string.rep("f", 128)

local function close_exporter(exp)
  if not exp then return end
  if exp.acc then r.DestroyAudioAccessor(exp.acc); exp.acc = nil end
  if exp.writer then pcall(function() exp.writer:close() end); exp.writer = nil end
  exp.buf = nil
end

local function clear_snapshots(job)
  for _,name in ipairs({"input.bin","disk.bin","candidate.bin"}) do
    os.remove(job.job_dir .. "\\" .. name)
  end
end

local function same_project(job)
  local proj,path = r.EnumProjects(-1,"")
  return proj == job.proj and (path or "") == (job.project_rpp or "")
      and r.GetProjectStateChangeCount(proj) == job.revision
end

local function take_snapshot(job)
  local disk = assert(read_text(job.project_rpp), "无法读取原工程")
  local temp = job.project_rpp .. ".melodyne_bak_" .. job.token .. ".copy"
  assert(not r.file_exists(temp), "临时文件已存在")
  r.Main_SaveProjectEx(job.proj, temp, 0)
  local data = read_text(temp)
  os.remove(temp)
  assert(data and data:find("<REAPER_PROJECT",1,true) and data:match(">%s*$"), "工程副本保存不完整")
  write_text(job.job_dir .. "\\input.bin", data)
  write_text(job.job_dir .. "\\disk.bin", disk)
end

local function cancel_job(reason)
  local job = ui.job
  if not job then return end
  close_exporter(job.exp)
  if job.launched and job.cancel_file then
    pcall(write_text, job.cancel_file, "1")
  end
  if not job.launched or r.file_exists(job.result_file) then clear_snapshots(job) end
  ui.job = nil
  set_status(reason or "已取消修音任务。", nil, "normal")
end

local function start_item_export(job, task)
  local exp = {}
  local ch = task.ch
  local n_samples = math.max(1, math.floor(task.read_len * EXPORT_SR + 0.5))
  local bytes = n_samples * ch * 4
  assert(bytes < 0xFFFFFF00, "单段音频过长，请启用时间选区分段处理")
  local acc = assert(r.CreateTakeAudioAccessor(task.take), "无法读取音频片段，请确认媒体文件在线")
  local acc_start = r.GetAudioAccessorStartTime(acc)
  local writer = assert(io.open(task.wav, "wb"), "无法创建临时导出文件：" .. task.wav)
  local align = 4 * ch
  assert(writer:write(
    "RIFF" .. string.pack("<I4", 36 + bytes) .. "WAVEfmt " ..
    string.pack("<I4I2I2I4I4I2I2", 16, 3, ch, EXPORT_SR, EXPORT_SR * align, align, 32) ..
    "data" .. string.pack("<I4", bytes)
  ))
  exp.acc = acc
  exp.acc_start = acc_start
  exp.read_start = acc_start + task.clip_left
  exp.ch = ch
  exp.total = n_samples
  exp.cursor = 0
  exp.writer = writer
  exp.buf = r.new_array(16384 * ch)
  job.exp = exp
end

local function pump_exporter(job)
  local exp = job.exp
  local n = math.min(exp.total - exp.cursor, 16384)
  exp.buf.clear()
  local ret = r.GetAudioAccessorSamples(exp.acc, EXPORT_SR, exp.ch, exp.read_start + exp.cursor / EXPORT_SR, n, exp.buf)
  assert(ret and ret >= 0, "读取轨道音频采样失败，请检查离线媒体")
  local len = n * exp.ch
  local v = exp.buf.table(1, len)
  local blocks = {}
  for i = 1, len, 128 do
    local last = math.min(len, i + 127)
    blocks[#blocks + 1] = string.pack(
      last == i + 127 and PACK_128 or ("<" .. string.rep("f", last - i + 1)),
      table.unpack(v, i, last)
    )
  end
  assert(exp.writer:write(table.concat(blocks)))
  exp.cursor = exp.cursor + n
  job.exported_samples = job.exported_samples + n
  if exp.cursor >= exp.total then
    close_exporter(exp)
    job.exp = nil
    return true
  end
  return false
end

local function find_track_by_guid(proj, guid)
  for idx = 0, r.CountTracks(proj) - 1 do
    local tr = r.GetTrack(proj, idx)
    if r.GetTrackGUID(tr) == guid then
      return tr, idx
    end
  end
  return nil, nil
end

local function find_item_by_guid(proj, guid)
  if not guid then return nil end
  for idx = 0, r.CountMediaItems(proj) - 1 do
    local it = r.GetMediaItem(proj, idx)
    local _, g = r.GetSetMediaItemInfo_String(it, "GUID", "", false)
    if g == guid then return it end
  end
  return nil
end

local function insert_result_track(job, out_wav)
  local proj = job.proj
  if not r.ValidatePtr(proj, "ReaProject*") then
    error("原工程已关闭，音频已保存至：" .. out_wav)
  end
  local target_tr, target_idx = find_track_by_guid(proj, job.target_guid)
  assert(target_tr, "原轨道已改变，未插入输出")
  local insert_idx = target_idx + 1
  local created_guid, created_item = nil, nil

  r.Undo_BeginBlock2(proj)
  r.PreventUIRefresh(1)

  local ok_apply, apply_err = pcall(function()
    local inherit_depth = 0
    if target_tr then
      local d = math.floor(r.GetMediaTrackInfo_Value(target_tr, "I_FOLDERDEPTH") + 0.5)
      if d < 0 then
        r.SetMediaTrackInfo_Value(target_tr, "I_FOLDERDEPTH", 0)
        inherit_depth = d
      end
    end

    r.InsertTrackInProject(proj, insert_idx, 0)
    local new_tr = r.GetTrack(proj, insert_idx)
    created_guid = r.GetTrackGUID(new_tr)
    local mode_info = get_mode_info(job.mode)
    local new_name = string.format("%s · %s", job.target_name, mode_info.short)
    r.GetSetMediaTrackInfo_String(new_tr, "P_NAME", new_name, true)
    r.SetMediaTrackInfo_Value(new_tr, "I_FOLDERDEPTH", inherit_depth)
    r.SetMediaTrackInfo_Value(new_tr, "I_CUSTOMCOLOR", mode_info.color + 0x1000000)

    local src = assert(r.PCM_Source_CreateFromFile(out_wav), "无法加载音频文件：" .. out_wav)
    local wav_len = r.GetMediaSourceLength(src)
    local item = assert(r.AddMediaItemToTrack(new_tr), "无法在新轨道上创建音频片段")
    local take = assert(r.AddTakeToMediaItem(item), "无法创建 Take")
    r.SetMediaItemTake_Source(take, src)
    r.SetMediaItemInfo_Value(item, "D_POSITION", job.t_start)
    r.SetMediaItemInfo_Value(item, "D_LENGTH", wav_len > 0 and wav_len or job.duration)
    r.SetMediaItemInfo_Value(item, "B_LOOPSRC", 0)
    local fname = out_wav:match("([^/\\]+)$") or new_name
    r.GetSetMediaItemTakeInfo_String(take, "P_NAME", fname, true)

    r.UpdateItemInProject(item)
    created_item = item

    if job.partial_range then
      -- An exported WAV cannot replace the omitted audio outside the selection.
      r.SetMediaTrackInfo_Value(new_tr, "B_MUTE", 1)
    elseif job.mute_source then
      if job.target_scope == "track" and not job.use_range and target_tr then
        r.SetMediaTrackInfo_Value(target_tr, "B_MUTE", 1)
      elseif job.target_item_guids and #job.target_item_guids > 0 then
        for _, g in ipairs(job.target_item_guids) do
          local src_it = find_item_by_guid(proj, g)
          if src_it then
            r.SetMediaItemInfo_Value(src_it, "B_MUTE", 1)
          end
        end
      end
    end

    r.Main_OnCommandEx(40289, 0, proj) -- Unselect all items
    r.SetMediaItemSelected(item, true)
    r.SetOnlyTrackSelected(new_tr)
    r.Main_OnCommandEx(40441, 0, proj) -- Build peaks for selected items
  end)

  r.PreventUIRefresh(-1)
  r.UpdateArrange()
  r.TrackList_AdjustWindows(false)
  r.Undo_EndBlock2(proj, "模仿修音 · 新建修音轨", ok_apply and -1 or 0)

  if not ok_apply then error(apply_err, 0) end
  return created_guid, created_item
end

local function start_job()
  local py = find_python()
  if not py then
    set_status("请先在脚本目录运行 install.cmd 安装依赖", nil, "error")
    return
  end
  if not r.file_exists(BACKEND_SCRIPT) then
    set_status("缺少后端脚本：" .. BACKEND_SCRIPT, nil, "error")
    return
  end

  refresh_project()
  local ref, ref_items = role_resolved(ui.ref)
  local target, target_items, tgt_min, tgt_max, tgt_ch = role_resolved(ui.target)
  if not ref or #ref_items == 0 or not target or #target_items == 0 then
    set_status("请先同时选定「参考片段」和「待修片段」（可点“取选中片段”）。", nil, "error")
    return
  end
  if ref.id == target.id then
    set_status("参考片段与待修片段不能在同一条轨道上。", nil, "error")
    return
  end

  local t_start, t_end = tgt_min, tgt_max
  local r_a, r_b = time_range()
  if ui.use_range then
    if not r_a or not r_b or r_b <= r_a + 0.2 then
      set_status("请先在编曲区框选至少 0.2 秒的时间选区，或取消勾选时间选区。", nil, "error")
      return
    end
    t_start = math.max(t_start, r_a)
    t_end = math.min(t_end, r_b)
    if t_end <= t_start + 0.2 then
      set_status("时间选区与所选待修片段没有足够重叠（需至少 0.2 秒）。", nil, "error")
      return
    end
  end

  local duration = t_end - t_start
  if duration < 0.2 then
    set_status("待修音频范围过短（不足 0.2 秒）。", nil, "error")
    return
  end

  local token = uid()
  local job_dir = WORK_ROOT .. "\\" .. token
  local tmp_wav_dir = job_dir .. "\\clips"
  r.RecursiveCreateDirectory(tmp_wav_dir, 0)

  local export_queue = {}
  local target_manifest, ref_manifest = {}, {}
  local target_item_guids, target_spans = {}, {}
  local partial_range, unsafe_item = false, false
  local total_samples = 0

  local function enqueue(items, manifest, prefix, record_guids)
    local idx = 0
    for _, it in ipairs(items) do
      local clip_l = math.max(it.pos, t_start)
      local clip_r = math.min(it.pos + it.len, t_end)
      if clip_r - clip_l > 0.005 then
        idx = idx + 1
        local wav_path = string.format("%s\\%s_%03d.wav", tmp_wav_dir, prefix, idx)
        local clip_left = clip_l - it.pos
        local read_len = clip_r - clip_l
        local n_samples = math.max(1, math.floor(read_len * EXPORT_SR + 0.5))
        total_samples = total_samples + n_samples
        export_queue[#export_queue + 1] = {
          take = it.take,
          ch = it.ch,
          clip_left = clip_left,
          read_len = read_len,
          wav = wav_path,
        }
        manifest[#manifest + 1] = {
          wav = wav_path,
          offset = clip_l - t_start,
          clip_left = clip_left,
          full_length = it.len,
          vol = it.vol,
          fadein = it.fadein,
          fadeout = it.fadeout,
          fadein_shape = it.fadein_shape,
          fadeout_shape = it.fadeout_shape,
        }
        if record_guids then
          record_guids[#record_guids + 1] = it.id
          partial_range = partial_range or clip_l > it.pos + 1e-7 or clip_r < it.pos + it.len - 1e-7
          local src = r.GetMediaItemTake_Source(it.take)
          unsafe_item = unsafe_item or it.source_name == "" or it.playrate <= 0
            or r.GetTakeNumStretchMarkers(it.take) > 0 or r.GetMediaSourceParent(src) ~= nil
            or (r.GetMediaItemInfo_Value(it.item,"B_LOOPSRC") > 0
                and it.soffs + it.len * it.playrate > r.GetMediaSourceLength(src) + 1e-5)
            or (it.playrate ~= 1 and r.GetMediaItemTakeInfo_Value(it.take, "B_PPITCH") == 0)
          target_spans[#target_spans+1] = {
            guid=it.id, source_name=it.source_name, pos=it.pos, soffs=it.soffs,
            playrate=it.playrate, item_pitch=it.item_pitch, left=clip_l, right=clip_r,
            existing_fx=take_has_melodyne(it.take),
          }
        end
      end
    end
  end

  enqueue(target_items, target_manifest, "tgt", target_item_guids)
  enqueue(ref_items, ref_manifest, "ref", nil)

  if #target_manifest == 0 then
    set_status("所选范围内待修片段没有有效音频。", nil, "error")
    return
  end
  if #ref_manifest == 0 then
    set_status("所选参考片段与待修片段不在同一时间段，请核对两者的片段位置。", nil, "error")
    return
  end

  save_prefs()
  local mode_info = get_mode_info(ui.mode)
  local _, proj_file = r.EnumProjects(-1, "")
  local actual_mode = ui.mode
  local is_inplace = mode_info.is_inplace and proj_file ~= nil and proj_file ~= ""
  if mode_info.is_inplace and not is_inplace then
    set_status("请先保存工程，再给原片段挂 Melodyne 事件 FX。", nil, "error")
    return
  end
  if is_inplace and (unsafe_item or track_has_melodyne(target.track)) then
    set_status("特殊拉伸、循环源或轨道已有 Melodyne，未修改原片段。", nil, "error")
    return
  end
  local output_wav
  if not is_inplace then output_wav = choose_output_wav(ui.project, target.name, mode_info.short) end
  local output_rpp = mode_info.has_rpp and choose_output_rpp(ui.project, target.name, mode_info.short) or nil
  local bpm = r.Master_GetTempo()
  if not bpm or bpm < 20 or bpm > 320 then bpm = 120 end

  local proj_dir = (proj_file and proj_file ~= "") and proj_file:match("^(.*)[/\\]") or nil
  local backup_rpp = (is_inplace and proj_dir) and string.format("%s\\制作记录\\melodyne_bak_操作前_%s.rpp", proj_dir, token) or nil

  -- If chosen reference clip(s) have Melodyne 5 on Take/Track FX and project is saved,
  -- flush current project save so any just-edited Melodyne notes are written to disk,
  -- then pass ref_melodyne metadata so Python reads the exact post-Melodyne pitch without rendering!
  local ref_melodyne = nil
  if proj_file and proj_file ~= "" then
    local mel_ref_items = {}
    for _, it in ipairs(ref_items) do
      if it.has_melodyne and it.source_name and it.source_name ~= "" then
        local clip_l = math.max(it.pos, t_start)
        local clip_r = math.min(it.pos + it.len, t_end)
        if clip_r - clip_l > 0.005 then
          mel_ref_items[#mel_ref_items + 1] = {
            source_name = it.source_name,
            pos = it.pos,
            len = it.len,
            soffs = it.soffs,
            playrate = it.playrate,
            item_pitch = it.item_pitch,
          }
        end
      end
    end
    if #mel_ref_items > 0 then
      if not is_inplace then r.Main_SaveProject(ui.project, false) end
      ref_melodyne = { rpp = is_inplace and (job_dir .. "\\input.bin") or proj_file, items = mel_ref_items }
    end
  end

  ui.job = {
    proj = ui.project,
    project_rpp = (proj_file and proj_file ~= "") and proj_file or nil,
    backup_rpp = backup_rpp,
    ref_melodyne = ref_melodyne,
    inplace = is_inplace,
    phase = "export",
    python = py,
    token = token,
    job_dir = job_dir,
    job_json = job_dir .. "\\job.json",
    target_spans = target_spans,
    partial_range = partial_range,
    use_range = ui.use_range,
    progress_file = job_dir .. "\\progress.json",
    result_file = job_dir .. "\\result.json",
    cancel_file = job_dir .. "\\cancel.flag",
    cleanup_dir = tmp_wav_dir,
    target_guid = target.id,
    target_name = target.name,
    target_scope = ui.target.scope,
    target_item_guids = target_item_guids,
    ref_name = ref.name,
    mode = actual_mode,
    strength = ui.strength,
    ref_shift = ui.ref_shift,
    vocal_key = ui.vocal_key,
    mute_source = not is_inplace and ui.mute_source,
    t_start = t_start,
    duration = duration,
    bpm = bpm,
    channels = tgt_ch,
    output_wav = output_wav,
    output_rpp = output_rpp,
    queue = export_queue,
    q_idx = 0,
    total_samples = math.max(1, total_samples),
    exported_samples = 0,
    target_manifest = target_manifest,
    ref_manifest = ref_manifest,
    launched = nil,
    next_poll = 0,
    progress = 0.0,
    stage = "正在导出所选片段音频…",
  }
  if is_inplace then
    local ok, err = pcall(take_snapshot, ui.job)
    if not ok then
      clear_snapshots(ui.job)
      ui.job = nil
      set_status("无法建立工程副本，未开始修音", tostring(err), "error")
      return
    end
  end
  ui.job.revision = r.GetProjectStateChangeCount(ui.project)
  set_status(
    "正在从 REAPER 导出所选片段音频…",
    string.format("待修 %d 段 · 参考 %d 段 · %s – %s", #target_manifest, #ref_manifest, time_label(t_start), time_label(t_end)),
    "normal"
  )
end

local function step_job()
  local job = ui.job
  if not job then return end

  if not same_project(job) then
    cancel_job("工程已修改或已切换，任务停止，保留你的编辑。")
    return
  end
  if job.phase == "export" then
    local ok, err = pcall(function()
      for _ = 1, 3 do
        if not job.exp then
          job.q_idx = job.q_idx + 1
          if job.q_idx > #job.queue then
            local backend_mode = job.inplace and "melodyne_takefx" or job.mode
            local spec = {
              mode = backend_mode,
              strength = job.strength,
              ref_shift = job.ref_shift,
              vocal_key = job.vocal_key,
              sr = EXPORT_SR,
              channels = job.channels,
              t_start = job.t_start,
              duration = job.duration,
              bpm = job.bpm,
              target_name = job.target_name,
              target_items = job.target_manifest,
              ref_items = job.ref_manifest,
              ref_melodyne = job.ref_melodyne,
              reaper_dir = r.GetExePath(),
              resource_dir = r.GetResourcePath(),
              output_wav = job.output_wav,
              output_rpp = job.output_rpp,
              project_rpp = job.project_rpp,
              backup_rpp = job.backup_rpp,
              target_guid = job.target_guid,
              target_spans = job.target_spans,
              progress_file = job.progress_file,
              result_file = job.result_file,
              cancel_file = job.cancel_file,
              cleanup_dir = job.cleanup_dir,
            }
            write_text(job.job_json, json_encode(spec))
            local cmd = string.format('"%s" -B -X utf8 "%s" --job "%s"', job.python, BACKEND_SCRIPT, job.job_json)
            local ret = r.ExecProcess(cmd, -1)
            assert(ret ~= nil, "无法启动模仿修音后台进程")
            job.launched = r.time_precise()
            job.phase = "run"
            job.progress = 0.22
            job.stage = job.inplace and "正在对齐参考轨音高曲线…" or "已启动修音引擎，正在分析音频…"
            set_status(job.stage, "过程不阻塞 REAPER，可随时点取消", "normal")
            return
          end
          start_item_export(job, job.queue[job.q_idx])
        end
        pump_exporter(job)
      end
      job.progress = 0.20 * math.min(1.0, job.exported_samples / job.total_samples)
      job.stage = string.format("正在导出轨道音频 (%d/%d)…", math.min(job.q_idx, #job.queue), #job.queue)
      set_status(job.stage, nil, "normal")
    end)
    if not ok then
      close_exporter(job.exp)
      clear_snapshots(job)
      ui.job = nil
      set_status("导出轨道音频失败", tostring(err):gsub("^.-:%d+: ", ""), "error")
    end
    return
  end

  local now = r.time_precise()

  if now < job.next_poll then return end
  job.next_poll = now + 0.12

  local res_txt = read_text(job.result_file)
  if res_txt then
    local res = json_decode(res_txt)
    os.remove(job.progress_file)
    if not job.inplace then os.remove(job.result_file) end

    if not res or not res.ok then clear_snapshots(job) end
    if not res then
      ui.job = nil
      set_status("修音结果解析失败，请重试。", nil, "error")
      return
    end
    if res.cancelled then
      ui.job = nil
      set_status("修音已取消。", nil, "normal")
      return
    end
    if not res.ok then
      ui.job = nil
      set_status("修音失败：" .. tostring(res.error or "未知错误"), nil, "error")
      return
    end

    if job.inplace then
      if not same_project(job) or r.file_exists(job.cancel_file) or res.track_guid ~= job.target_guid then
        cancel_job("主工程状态变化，未写入修音。")
        return
      end
      -- A short, synchronous compare-and-replace. The worker never writes the live project.
      local cmd = string.format('"%s" -B -X utf8 "%s\\project_safety.py" "%s"', job.python, BACKEND_DIR, job.job_dir)
      local out = r.ExecProcess(cmd, 10000)
      if not out or not out:match("^0%s") then
        ui.job = nil
        set_status("工程文件已变化或写入失败，未自动重载。", tostring(out or ""), "error")
        return
      end
      ui.job = nil
      if not same_project(job) then
        set_status("副本已写入磁盘，当前标签变化，未重载。", nil, "error")
        return
      end
      r.Main_openProject("noprompt:" .. job.project_rpp)
      local p, path = r.EnumProjects(-1, "")
      ui.project, ui.revision = p, -1
      local it = path == job.project_rpp and find_item_by_guid(p, job.target_spans[1].guid)
      local tk = it and r.GetActiveTake(it)
      if not tk or not take_has_melodyne(tk) then
        set_status("未确认原片段事件 FX，操作前备份在制作记录。", nil, "error")
        return
      end
      for i=0,r.TakeFX_GetCount(tk)-1 do
        local _, name = r.TakeFX_GetFXName(tk,i)
        if name:lower():find("melodyne",1,true) then r.TakeFX_Show(tk,i,3); break end
      end
      clear_snapshots(job)
      os.remove(job.job_json)
      os.remove(job.result_file)
      local st = res.stats or {}
      local info_parts = {}
      if st.detected_key then
        info_parts[#info_parts + 1] = tostring(st.detected_key)
      end
      if st.ref_from_melodyne then
        info_parts[#info_parts + 1] = "免渲染直读参考轨Melodyne"
      end
      if st.melodyne_ref_edited then
        info_parts[#info_parts + 1] = string.format("音高 %d/%d", st.melodyne_ref_edited + (st.melodyne_scale_edited or 0), st.melodyne_total_notes or 0)
      end
      if st.median_shift_cents then info_parts[#info_parts + 1] = string.format("中位修正 %.0f 音分", st.median_shift_cents) end
      if st.octave_shift and st.octave_shift ~= 0 then
        info_parts[#info_parts + 1] = string.format("自动八度折算 %+d 半音", st.octave_shift)
      end
      local main_msg = "修音完成 · Melodyne 已挂到原片段，轨道与静音状态不变"
      local kind = "accent"
      if st.key_mismatch_semi and st.key_mismatch_semi ~= 0 then
        main_msg = string.format("修音完成（警告：参考与待修疑差 %+d 半音，请确认是否选错参考轨或需填参考移调）", st.key_mismatch_semi)
        kind = "error"
      end
      set_status(main_msg,
        (#info_parts > 0 and table.concat(info_parts, " · ") or "点击事件蓝色 FX 随时微调"),
        kind)
      return
    end

    -- Standard single-phase completion (run)
    local finished_job = job
    ui.job = nil
    os.remove(finished_job.job_json)
    os.remove(finished_job.cancel_file)

    local st = res.stats or {}
    local info_parts = {}
    if st.elapsed_sec then info_parts[#info_parts + 1] = string.format("耗时 %.1fs", st.elapsed_sec) end
    if st.melodyne_ref_edited then
      info_parts[#info_parts + 1] = string.format("直写 %d/%d 个音符", st.melodyne_ref_edited + (st.melodyne_scale_edited or 0), st.melodyne_total_notes or 0)
    end
    if st.median_shift_cents then info_parts[#info_parts + 1] = string.format("中位修正 %.0f 音分", st.median_shift_cents) end
    if st.detected_key then info_parts[#info_parts + 1] = tostring(st.detected_key) end
    if st.octave_shift and st.octave_shift ~= 0 then
      info_parts[#info_parts + 1] = string.format("自动八度折算 %+d 半音", st.octave_shift)
    end

    if res.rpp then
      ui.last_rpp = res.rpp
    end

    if res.output then
      local ok_add, add_err = pcall(insert_result_track, finished_job, res.output, st, false)
      if not ok_add then
        set_status("新轨道创建失败", tostring(add_err):gsub("^.-:%d+: ", ""), "error")
        return
      end
      local fname = tostring(res.output):match("([^/\\]+)$") or tostring(res.output)
      local msg = finished_job.partial_range and "局部 WAV 已生成，新轨静音待听，原声未改动" or res.rpp
        and "修音完成 · 已建新轨并保留可编辑工程工程（可点下方按钮微调）"
        or "修音完成 · 已单独新建轨道（Ctrl+Z 可撤销）"
      set_status(msg, fname .. (#info_parts > 0 and ("  |  " .. table.concat(info_parts, " · ")) or ""), "accent")
    elseif res.rpp then
      local ok_open = open_editable_rpp_tab(res.rpp)
      local fname = tostring(res.rpp):match("([^/\\]+)$") or tostring(res.rpp)
      set_status(
        ok_open and "已生成 可编辑工程并在新标签页打开（直接拖拽音符微调）" or "可编辑工程已生成",
        fname .. (#info_parts > 0 and ("  |  " .. table.concat(info_parts, " · ")) or ""),
        "accent"
      )
    end
    return
  end

  local prog_txt = read_text(job.progress_file)
  if prog_txt then
    local prog = json_decode(prog_txt)
    if prog and prog.percent then
      job.progress = 0.22 + 0.78 * (math.max(0, math.min(100, prog.percent)) / 100.0)
      job.stage = prog.stage or job.stage
      set_status(job.stage, string.format("进度 %.0f%%  ·  已运行 %.0f 秒", job.progress * 100, now - job.launched), "normal")
    end
  else
    local elapsed = now - job.launched
    if elapsed > 45 then
      cancel_job("后台修音进程启动超时，请检查 Python 环境。")
      return
    end
    set_status(job.stage, string.format("正在初始化环境… %.0f 秒", elapsed), "normal")
  end

  local max_wait = (job.mode == "melodyne_edit" or job.mode == "melodyne_wav" or job.mode == "imitate_opentune")
    and math.max(300, job.duration * 3.5 + 120)
    or math.max(180, job.duration * 2.0 + 60)
  if job.inplace then max_wait = max_wait + 245 end
  if now - job.launched > max_wait then
    cancel_job("修音执行超时，已中止任务。")
  end
end

-- ---------- Native gfx UI ----------

local color = {
  bg = {0.062, 0.076, 0.094},
  card = {0.100, 0.123, 0.150},
  ctrl = {0.148, 0.184, 0.222},
  hover = {0.195, 0.252, 0.300},
  active = {0.115, 0.330, 0.365},
  primary = {0.070, 0.420, 0.400},
  primary_hover = {0.095, 0.520, 0.490},
  danger = {0.520, 0.180, 0.180},
  danger_hover = {0.640, 0.220, 0.220},
  border = {0.185, 0.230, 0.275},
  text = {0.93, 0.96, 0.98},
  muted = {0.67, 0.74, 0.80},
  subdued = {0.48, 0.54, 0.60},
  accent = {0.47, 0.89, 0.79},
  err = {0.98, 0.52, 0.50},
  warn = {0.96, 0.80, 0.42},
}

local function fill(c, x, y, w, h)
  gfx.set(c[1], c[2], c[3], 1)
  gfx.rect(x, y, w, h, 1)
end

local function stroke(c, x, y, w, h)
  gfx.set(c[1], c[2], c[3], 1)
  gfx.rect(x, y, w, h, 0)
end

local function fit(text, width)
  if width <= 10 or gfx.measurestr(text) <= width then return text end
  local dots = "…"
  while text ~= "" and gfx.measurestr(text .. dots) > width do
    local off = utf8.offset(text, -1)
    text = text:sub(1, (off or #text) - 1)
  end
  return text .. dots
end

local function draw_text(text, x, y, size, shade, width)
  gfx.setfont(1, "Microsoft YaHei", size)
  gfx.set(shade[1], shade[2], shade[3], 1)
  gfx.x, gfx.y = x, y
  gfx.drawstr(width and fit(text, width) or text)
end

local function button(text, x, y, w, h, enabled, style)
  local hover = gfx.mouse_x >= x and gfx.mouse_x < x + w and gfx.mouse_y >= y and gfx.mouse_y < y + h
  local shade = color.ctrl
  if not enabled then
    shade = color.card
  elseif style == "primary" then
    shade = hover and color.primary_hover or color.primary
  elseif style == "danger" then
    shade = hover and color.danger_hover or color.danger
  elseif style == "active" then
    shade = hover and color.primary_hover or color.active
  elseif hover then
    shade = color.hover
  end
  fill(shade, x, y, w, h)
  stroke(color.border, x, y, w, h)
  local fg = enabled and color.text or color.subdued
  local size = 16
  gfx.setfont(1, "Microsoft YaHei", size)
  local _, th = gfx.measurestr("模仿")
  local ty = y + math.floor((h - th) / 2)
  if style == "menu" then
    draw_text(text, x + 10, ty, size, fg, w - 30)
    draw_text("▾", x + w - 19, ty, size, fg)
  else
    local lbl = fit(text, w - 10)
    draw_text(lbl, x + math.floor((w - gfx.measurestr(lbl)) / 2), ty, size, fg)
  end
  return enabled and hover and ui.clicked
end

local function popup_menu(items, current_val, key_field, label_field, x, y)
  local labels = {}
  for i, it in ipairs(items) do
    local name = tostring(it[label_field]):gsub("[\r\n\t]", " "):gsub("|", "｜")
    labels[i] = (it[key_field] == current_val and "!" or "") .. name
  end
  gfx.x, gfx.y = x, y
  local choice = gfx.showmenu(table.concat(labels, "|"))
  return items[choice]
end

local function popup_clip_menu(track, role, x, y)
  local selected_set = {}
  if role.scope == "clips" then
    for _, g in ipairs(role.clip_guids or {}) do selected_set[g] = true end
  end
  local labels = {}
  for i, it in ipairs(track.items) do
    local name = tostring(it.label):gsub("[\r\n\t]", " "):gsub("|", "｜")
    labels[i] = (selected_set[it.id] and "!" or "") .. name
  end
  local sep_idx = #labels + 1
  labels[sep_idx] = ""
  local all_cnt = (#track.active_items > 0) and #track.active_items or #track.items
  labels[sep_idx + 1] = (role.scope == "track" and "!" or "") .. string.format("整条轨道（全部未静音片段 · %d 段）", all_cnt)

  gfx.x, gfx.y = x, y
  local choice = gfx.showmenu(table.concat(labels, "|"))
  if choice <= 0 then return nil, nil end
  if choice <= #track.items then
    return "clip", track.items[choice]
  end
  -- Note: REAPER showmenu skips separator entries in its 1-based return index!
  if choice == #track.items + 1 then
    return "track", nil
  end
  return nil, nil
end

local function draw_role_row(title, role, other_role, is_ref, y, w, busy)
  local pad = 20
  local btn_w = 104
  local track_w = math.floor((w - pad * 2 - btn_w - 16) * 0.31)
  local clip_x = pad + track_w + 8
  local clip_w = w - pad - btn_w - 8 - clip_x
  local quick_x = w - pad - btn_w

  local entry, sel_items, _, _, _, has_mel, clip_lbl = role_resolved(role)
  draw_text(title, pad, y, 16, color.muted)
  if is_ref and entry then
    if is_likely_full_mix_track(entry) then
      draw_text("警告：疑似含伴奏全曲轨，强烈建议改选 (Vocals)！", pad + 266, y + 1, 14, color.err, w - pad * 2 - 270)
    elseif has_mel then
      draw_text("已检测到 Melodyne · 将直接按音符块精准对准", pad + 266, y + 1, 14, color.accent, w - pad * 2 - 270)
    elseif entry.pitch_fx then
      draw_text("提示：检测到移调插件 " .. entry.pitch_fx, pad + 266, y + 1, 14, color.warn, w - pad * 2 - 270)
    end
  elseif (not is_ref) and entry and #sel_items == 0 and #entry.items > 1 then
    draw_text("请从右侧选择具体片段，或点「取选中片段」", pad + 266, y + 1, 14, color.warn, w - pad * 2 - 270)
  end

  local cy, ch = y + 24, 34
  if button(entry and entry.label or "选择轨道…", pad, cy, track_w, ch, not busy and #ui.tracks > 0, "menu") then
    local picked = popup_menu(ui.tracks, role.track, "id", "label", pad, cy + ch)
    if picked and picked.id ~= role.track then
      assign_role_track(role, other_role, picked)
      set_status("已切换轨道，请确认所选片段。", nil, "normal")
    end
  end

  if button(clip_lbl, clip_x, cy, clip_w, ch, not busy and entry ~= nil, "menu") then
    local kind, picked = popup_clip_menu(entry, role, clip_x, cy + ch)
    if kind == "clip" and picked then
      role.scope = "clips"
      role.clip_guids = { picked.id }
      local synced = maybe_sync_partner_clips(role, other_role)
      set_status(
        synced and "已选定片段，并自动匹配同时间段对应片段。" or "已选定音频片段，可开始模仿修音。",
        nil,
        "normal"
      )
    elseif kind == "track" then
      role.scope = "track"
      role.clip_guids = {}
      set_status("已切换为整轨模式，按该轨未静音片段处理。", nil, "normal")
    end
  end

  if button("取选中片段", quick_x, cy, btn_w, ch, not busy and #ui.tracks > 0) then
    pick_selected_clips(is_ref)
  end
end

local function draw()
  local w, h = gfx.w, gfx.h
  fill(color.bg, 0, 0, w, h)
  if w < 580 or h < 536 then
    draw_text("请将窗口拉大到至少 580 × 536", 18, 18, 16, color.text, math.max(50, w - 36))
    return false
  end

  local busy = ui.job ~= nil
  local pad = 20

  -- Header
  draw_text(TITLE, pad, 14, 24, color.text)
  if button("交换参考/待修", w - pad - 118, 14, 118, 32, not busy and (ui.ref.track ~= nil or ui.target.track ~= nil)) then
    ui.ref, ui.target = ui.target, ui.ref
    set_status("已交换参考片段与待修片段。", nil, "normal")
  end

  -- Clip selectors (Track + Clip + Pick Selected Clip)
  draw_role_row("参考片段（原唱 / 领唱，精确到片段）", ui.ref, ui.target, true, 56, w, busy)
  draw_role_row("待修片段（支持单段或多段选中）", ui.target, ui.ref, false, 124, w, busy)

  -- Mode selector
  local mode_info = get_mode_info(ui.mode)
  draw_text("修音模式", pad, 192, 16, color.muted)
  if button(mode_info.label, pad, 216, w - pad * 2, 34, not busy, "menu") then
    local picked = popup_menu(MODES, ui.mode, "id", "label", pad, 250)
    if picked then
      ui.mode = picked.id
      save_prefs()
    end
  end

  -- Row: Strength presets
  draw_text("模仿 / 修音强度", pad, 264, 15, color.muted)
  local sx = pad
  local sw = math.floor((w - pad * 2 - 5 * 6) / 6)
  for _, val in ipairs(STRENGTH_PRESETS) do
    local is_cur = math.abs(ui.strength - val) < 0.005
    local lbl = string.format("%d%%", math.floor(val * 100 + 0.5))
    if button(lbl, sx, 286, sw, 30, not busy, is_cur and "active" or nil) then
      ui.strength = val
      save_prefs()
    end
    sx = sx + sw + 6
  end

  -- Row: Ref transpose + Scale key
  local row_y = 328
  local left_w = math.floor((w - pad * 2 - 16) * 0.46)
  local right_x = pad + left_w + 16
  local right_w = w - pad - right_x

  draw_text("参考移调（若参考挂了移调插件可补填）", pad, row_y, 14, color.muted, left_w)
  local by = row_y + 22
  if button("-1", pad, by, 42, 30, not busy and ui.ref_shift > -12) then
    ui.ref_shift = math.max(-12, ui.ref_shift - 1)
  end
  local shift_txt = ui.ref_shift == 0 and "0 半音" or string.format("%+d 半音", ui.ref_shift)
  fill(color.card, pad + 46, by, left_w - 144, 30)
  stroke(color.border, pad + 46, by, left_w - 144, 30)
  gfx.setfont(1, "Microsoft YaHei", 15)
  local stw, sth = gfx.measurestr(shift_txt)
  draw_text(shift_txt, pad + 46 + math.floor((left_w - 144 - stw) / 2), by + math.floor((30 - sth) / 2), 15, color.text)
  if button("+1", pad + left_w - 94, by, 42, 30, not busy and ui.ref_shift < 12) then
    ui.ref_shift = math.min(12, ui.ref_shift + 1)
  end
  if button("归零", pad + left_w - 48, by, 48, 30, not busy and ui.ref_shift ~= 0) then
    ui.ref_shift = 0
  end

  draw_text(mode_info.uses_key and "人声音阶调性" or "人声音阶调性（模仿模式自动跟随参考）", right_x, row_y, 14, color.muted, right_w)
  if button(get_key_label(ui.vocal_key), right_x, by, right_w, 30, not busy and mode_info.uses_key, "menu") then
    local picked = popup_menu(KEY_OPTIONS, ui.vocal_key, "val", "label", right_x, by + 30)
    if picked then ui.vocal_key = picked.val end
  end

  -- Time selection and mute options
  local opt_y = 392
  local range_lbl = (ui.use_range and "☑" or "☐") .. " 仅时间选区"
  if button(range_lbl, pad, opt_y, 122, 30, not busy) then
    ui.use_range = not ui.use_range
  end
  local can_mute = not mode_info.is_inplace and not mode_info.is_edit
  local mute_lbl = can_mute and ((ui.mute_source and "☑" or "☐") .. (ui.use_range and " 仅静音整段" or " 静音原待修"))
    or (mode_info.is_inplace and "原轨不静音" or "保留原声")
  if button(mute_lbl, pad + 130, opt_y, 152, 30, not busy and can_mute) then
    ui.mute_source = not ui.mute_source
    save_prefs()
  end

  local scope_x = pad + 294
  local scope_w = w - pad - scope_x
  local ref_tr, ref_list = role_resolved(ui.ref)
  local tgt_tr, tgt_list, tgt_a, tgt_b = role_resolved(ui.target)
  if scope_w > 40 then
    local scope_txt = "未选待修片段"
    local scope_col = color.muted
    if ui.use_range then
      local a, b = time_range()
      scope_txt = (a and b and b > a) and ("选区 " .. time_label(a) .. "–" .. time_label(b)) or "请框选范围"
    elseif tgt_a and tgt_b then
      scope_txt = string.format("%s–%s (%s)", time_label(tgt_a), time_label(tgt_b), dur_label(tgt_b - tgt_a))
      if ui.target.scope == "track" and #tgt_list > 1 then
        scope_col = color.warn
      end
    end
    draw_text(scope_txt, scope_x, opt_y + 6, 13, scope_col, scope_w)
  end

  -- Status card + progress bar
  local card_y = 432
  local card_h = math.max(54, h - card_y - 58)
  fill(color.card, pad, card_y, w - pad * 2, card_h)
  stroke(color.border, pad, card_y, w - pad * 2, card_h)

  local st_color = ui.status_kind == "accent" and color.accent or (ui.status_kind == "error" and color.err or color.text)
  draw_text(ui.status, pad + 12, card_y + (ui.detail and 8 or 16), 16, st_color, w - pad * 2 - 24)
  if ui.detail then
    draw_text(ui.detail, pad + 12, card_y + 30, 14, color.muted, w - pad * 2 - 24)
  end
  if busy and ui.job then
    local bar_x, bar_y = pad + 12, card_y + card_h - 10
    local bar_w = w - pad * 2 - 24
    fill(color.bg, bar_x, bar_y, bar_w, 5)
    fill(color.accent, bar_x, bar_y, math.floor(bar_w * math.max(0.02, math.min(1.0, ui.job.progress))), 5)
  end

  -- Footer buttons
  local fy = h - 46
  local can_run = (not busy) and ref_tr ~= nil and #ref_list > 0 and tgt_tr ~= nil and #tgt_list > 0 and (ref_tr.id ~= tgt_tr.id)
  local run_label = mode_info.is_inplace and "开始原片段修音" or mode_info.is_edit and "开始模仿修音并打开可编辑页" or "开始模仿修音并建新轨"
  local run_w = mode_info.is_edit and 226 or 196
  if busy then
    if button("取消修音", pad, fy, 120, 34, true, "danger") then
      cancel_job("已请求取消修音任务。")
    end
  else
    if button(run_label, pad, fy, run_w, 34, can_run, "primary") then
      start_job()
    end
  end

  local next_x = pad + (busy and 128 or (run_w + 8))
  if button("刷新列表", next_x, fy, 84, 34, not busy) then
    ui.revision = -1
    refresh_project()
    set_status("已刷新工程轨道与片段列表。", nil, "normal")
  end

  if ui.last_rpp and r.file_exists(ui.last_rpp) then
    local open_x = next_x + 92
    local open_w = math.min(146, w - pad - 86 - open_x)
    if open_w >= 110 and button("打开可编辑工程", open_x, fy, open_w, 34, not busy, "active") then
      open_editable_rpp_tab(ui.last_rpp)
    end
  end

  if button("关闭", w - pad - 78, fy, 78, 34, true) then
    if busy then cancel_job() end
    return true
  end

  return false
end

local function frame()
  local key = gfx.getchar()
  if key < 0 or key == 27 then
    if ui.job then cancel_job() end
    return
  end
  if not ui.job then
    refresh_project()
  else
    step_job()
  end

  local down = (gfx.mouse_cap & 1) ~= 0
  ui.clicked = down and not ui.mouse_down
  ui.mouse_down = down

  if draw() then return end
  gfx.update()
  r.defer(frame)
end

local function main()
  local mx, my = r.GetMousePosition()
  local left, top, right, bottom = r.my_getViewport(mx, my, mx + 1, my + 1, mx, my, mx + 1, my + 1, true)
  local width, height = 720, 560
  gfx.init(TITLE, width, height, 0, math.floor((left + right - width) / 2), math.floor((top + bottom - height) / 2))
  r.atexit(function()
    if ui.job then cancel_job() end
    gfx.quit()
  end)
  refresh_project()
  frame()
end

main()
