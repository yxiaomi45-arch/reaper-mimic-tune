-- Loaded only in an isolated REAPER instance, on a private sibling of the live RPP.
local stage, targets, duration, log_path = ...
local r = reaper
local log = assert(io.open(log_path, "w"))
local p, path = r.EnumProjects(-1, "")
local function finish(msg)
  log:write(msg, "\n")
  log:close()
  if path:lower() == stage:lower() then
    if r.IsProjectDirty(p) ~= 0 then r.Main_SaveProject(p, false) end
    r.Main_OnCommand(40004, 0)
  end
end

local function melodyne(tk)
  for i=0,r.TakeFX_GetCount(tk)-1 do
    local _, name = r.TakeFX_GetFXName(tk, i)
    if name:lower():find("melodyne", 1, true) then return i end
  end
end

local function prepare()
  assert(path:lower() == stage:lower(), "工程副本路径不符")
  local found, selected, names = {}, {}, {}
  for i=0,r.CountMediaItems(p)-1 do
    local it = r.GetMediaItem(p,i)
    local _, id = r.GetSetMediaItemInfo_String(it, "GUID", "", false)
    local tk = r.GetActiveTake(it)
    if tk then
      local src = r.GetMediaItemTake_Source(tk)
      local file = r.GetMediaSourceFileName(src)
      local name = file:match("([^/\\]+)$")
      if targets[id] then
        assert(name == targets[id], "片段来源变化")
        assert(not names[name] or names[name] == file, "同名素材冲突")
        names[name] = file
        found[id] = tk
      elseif melodyne(tk) then
        selected[name or ""] = true
      end
    end
  end
  for id, name in pairs(targets) do
    local tk = assert(found[id], "未找到原片段")
    assert(not selected[name], "其他片段也在用同源 Melodyne，已停止以保护手修")
    local idx = melodyne(tk)
    if not idx then
      idx = r.TakeFX_AddByName(tk,"VST3: Melodyne (Celemony)",1)
      if idx < 0 then idx = r.TakeFX_AddByName(tk,"Melodyne",1) end
    end
    assert(idx >= 0 and r.TakeFX_GetEnabled(tk,idx) and not r.TakeFX_GetOffline(tk,idx),
           "Melodyne 5 不可用或已被旁通")
  end
end

local started = r.time_precise()
local ready_at = started + math.max(5, math.min(20, 3.5 + duration * 0.08))
local deadline = started + math.max(30, math.min(160, duration * 0.45 + 22))
local size
local function poll()
  if r.time_precise() < ready_at then return r.defer(poll) end
  r.Main_SaveProject(p,false)
  local f = io.open(stage,"rb")
  if not f then return finish("副本保存失败") end
  local data = f:read("*a")
  f:close()
  if data:find("<ARA com.celemony.ara.",1,true) and size and math.abs(#data-size) <= 256 then
    return finish("OK_ANALYZED")
  end
  if r.time_precise() >= deadline then return finish("Melodyne 分析超时") end
  size = #data
  ready_at = r.time_precise() + 2.5
  r.defer(poll)
end
local ok, err = pcall(prepare)
if ok then r.defer(poll) else finish(tostring(err)) end
