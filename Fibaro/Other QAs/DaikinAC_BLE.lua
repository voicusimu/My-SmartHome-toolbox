-- Hillhouse Daikin Madoka local v1.1, HC3 QuickApp thermostat.
-- Install in the existing QA, preserving the parent and child's IDs.
-- Variables: madokaToken (required), madokaUrl (optional), pollSeconds (optional), debug (optional).
local json = json or require("json")

class 'DaikinFanChild'(QuickAppChild)
function DaikinFanChild:__init(device) QuickAppChild.__init(self, device) end
function DaikinFanChild:setValue(v) self.parent:setFanFromPercent(v) end
function DaikinFanChild:turnOn() self.parent:fanMedium() end
function DaikinFanChild:turnOff() self.parent:setFanFromPercent(0) end

class 'DaikinModeSwitchChild'(QuickAppChild)
function DaikinModeSwitchChild:__init(device) QuickAppChild.__init(self, device) end
function DaikinModeSwitchChild:turnOn()
    local key = self.parent.childModeById[self.id]
    if key then self.parent:setSpecialMode(key, true) end
end
function DaikinModeSwitchChild:turnOff()
    local key = self.parent.childModeById[self.id]
    if key then self.parent:setSpecialMode(key, false) end
end
function DaikinModeSwitchChild:setValue(v)
    if v == true or (tonumber(v) or 0) > 0 then self:turnOn() else self:turnOff() end
end

class 'DaikinRoomTempChild'(QuickAppChild)
function DaikinRoomTempChild:__init(device) QuickAppChild.__init(self, device) end
class 'DaikinFilterChild'(QuickAppChild)
function DaikinFilterChild:__init(device) QuickAppChild.__init(self, device) end

local FB_MODE = {HEAT="Heat", COOL="Cool", AUTO="Auto", FAN="Auto", DRY="Auto"}
local DISPLAY = {HEAT="Heat", COOL="Cool", AUTO="Auto", FAN="Fan Only", DRY="Dry"}
local FAN_LABEL = {LOW="Low", MID="Medium", HIGH="High", AUTO="Auto"}
local FAN_PCT = {LOW=33, MID=66, HIGH=99}
local API_MODE = {Off="OFF", Heat="HEAT", Cool="COOL", Auto="AUTO"}
local OFFLINE_GRACE_SECONDS = 45

function QuickApp:variable(name, default)
    local ok, value = pcall(function() return self:getVariable(name) end)
    if not ok or value == nil or value == "" then return default end
    return value
end

function QuickApp:setStatus(s) self:updateView("lblStatus", "text", s) end
function QuickApp:setFanLabel(s) self:updateView("lblFan", "text", s) end

function QuickApp:setModeLog(s)
    pcall(function() self:updateProperty("log", s) end)
end

function QuickApp:debugLog(s)
    if self.debugEnabled then self:trace(s) end
end

function QuickApp:markUnavailable(reason)
    self.online = false
    self.pending = {}
    self:setStatus("Offline | " .. tostring(reason))
    self:setFanLabel("Fan: unavailable")
    self:setModeLog("BLE unavailable; last values are stale")
    -- Never publish 0°C or Off to fabricate an unavailable reading.
    if self.deadPublished ~= true then
        pcall(function() self:updateProperty("dead", true) end)
        for _, c in pairs(self.childDevices or {}) do
            pcall(function() c:updateProperty("dead", true) end)
        end
        self.deadPublished = true
    end
end

function QuickApp:handleReadFailure(reason, immediate)
    self.online = false
    self.pending = {} -- do not replay writes after an uncertain response
    local now = os.time()
    if not self.firstFailureAt then
        self.firstFailureAt = now
        self:warning("Local status temporarily unavailable: " .. tostring(reason))
    end
    local elapsed = math.max(0, now - self.firstFailureAt)
    if immediate or not self.lastStatus or self.deadPublished == true or elapsed >= OFFLINE_GRACE_SECONDS then
        self:markUnavailable(reason)
    else
        -- Preserve the last confirmed values and HomeKit connectivity during a brief outage.
        -- Controls are disabled while the actual HVAC state is unknown.
        self:setStatus("Reconnecting | " .. tostring(reason) .. " | " .. elapsed .. "s")
        self:setModeLog("Reconnecting; last values may be stale")
    end
end

function QuickApp:markAvailable()
    self.online = true
    self.firstFailureAt = nil
    if self.deadPublished ~= false then
        pcall(function() self:updateProperty("dead", false) end)
        for _, c in pairs(self.childDevices or {}) do
            pcall(function() c:updateProperty("dead", false) end)
        end
        self.deadPublished = false
    end
end

function QuickApp:findChild(name, kind, idKey, classRef, allowCreate)
    local wantedId = tonumber(self:variable(idKey, nil))
    local matches, sameType = {}, {}
    for _, child in pairs(self.childDevices or {}) do
        local childType = child.type
        if not childType then
            local ok, info = pcall(function() return api.get("/devices/" .. child.id) end)
            if ok and info then childType = info.type end
        end
        if childType == kind then
            table.insert(sameType, child)
            if (wantedId and child.id == wantedId) or (not wantedId and child.name == name) then
                table.insert(matches, child)
            end
        end
    end
    if #matches == 1 then return matches[1] end
    if #matches > 1 or wantedId then
        self:error("Ambiguous/missing child " .. name .. "; check " .. idKey)
        return nil
    end
    for _, child in ipairs(sameType) do
        -- The two distinct known mode switches may coexist; don't mistake one for the other.
        local knownOther = kind == "com.fibaro.binarySwitch" and
            (child.name == "Daikin Dry Mode" or child.name == "Daikin Fan Only")
        if not knownOther then
            self:warning("Existing unnamed/renamed child of type " .. kind .. "; set " .. idKey)
            return nil
        end
    end
    if not allowCreate then
        self:warning("Child " .. name .. " missing; no automatic duplicate created")
        return nil
    end
    return self:createChildDevice({name=name, type=kind}, classRef)
end

function QuickApp:attachChildren()
    if type(self.initChildDevices) == "function" then
        self:initChildDevices({
            ["com.fibaro.multilevelSwitch"]=DaikinFanChild,
            ["com.fibaro.binarySwitch"]=DaikinModeSwitchChild,
            ["com.fibaro.temperatureSensor"]=DaikinRoomTempChild,
            ["com.fibaro.binarySensor"]=DaikinFilterChild
        })
    end
    local create = self:variable("createMissingCh", "false") == "true"
    self.fanChild = self:findChild("Daikin Fan", "com.fibaro.multilevelSwitch", "fanChildId", DaikinFanChild, create)
    self.roomTempChild = self:findChild("Daikin Room Temperature", "com.fibaro.temperatureSensor", "tempChildId", DaikinRoomTempChild, create)
    self.dryChild = self:findChild("Daikin Dry Mode", "com.fibaro.binarySwitch", "dryChildId", DaikinModeSwitchChild, create)
    self.fanOnlyChild = self:findChild("Daikin Fan Only", "com.fibaro.binarySwitch", "fanOnlyChildId", DaikinModeSwitchChild, create)
    self.filterChild = self:findChild("Daikin Filter", "com.fibaro.binarySensor", "filterChildId", DaikinFilterChild, true)
    self.childModeById = {}
    if self.dryChild then self.childModeById[self.dryChild.id] = "dry" end
    if self.fanOnlyChild then self.childModeById[self.fanOnlyChild.id] = "fanOnly" end
end

function QuickApp:onInit()
    self.debugEnabled = self:variable("debug", "false") == "true"
    self.base = tostring(self:variable("madokaUrl", "http://192.168.1.9:8766")):gsub("/+$", "")
    self.token = tostring(self:variable("madokaToken", ""))
    self.pollSeconds = math.max(10, math.min(60, tonumber(self:variable("pollSeconds", "15")) or 15))
    self.pending = {}
    self.busy = false
    self.online = false
    self.childModeById = {}
    self.http = net.HTTPClient({timeout=70000})
    self:updateProperty("supportedModes", {"Off", "Heat", "Cool", "Auto"})
    for _, mode in ipairs({"heating","cooling","auto"}) do
        self:updateProperty(mode .. "ThermostatSetpointCapabilitiesMin", 16)
        self:updateProperty(mode .. "ThermostatSetpointCapabilitiesMax", 32)
    end
    if #self.token < 32 or not self.base:match("^http://192%.168%.1%.9:8766$") then
        self:setStatus("Offline | Set madokaToken and madokaUrl")
        self:error("Local API token or address missing/invalid")
        return
    end
    self:attachChildren()
    self:setStatus("Connecting locally...")
    local function poll()
        self:refreshDevice()
        self.pollTimer = fibaro.setTimeout(self.pollSeconds * 1000, poll)
    end
    poll()
end

function QuickApp:request(method, path, payload, callback)
    self.http:request(self.base .. path, {
        options={
            method=method,
            headers={
                ["Accept"]="application/json",
                ["Content-Type"]="application/json",
                ["Authorization"]="Bearer " .. self.token
            },
            data=payload and json.encode(payload) or nil
        },
        success=function(r)
            local ok, data = pcall(json.decode, r.data or "")
            callback(tonumber(r.status) or 0, ok and data or nil)
        end,
        error=function(e)
            self:debugLog("HTTP " .. method .. " " .. path .. " failed")
            callback(0, nil)
        end
    })
end

function QuickApp:applyStatus(data)
    local s = data and data.status
    if not data or data.online ~= true or type(s) ~= "table" then return false end
    local power = s.power_state and s.power_state.turn_on
    local mode = s.operation_mode and s.operation_mode.operation_mode
    if type(power) ~= "boolean" or not FB_MODE[mode] then return false end
    local sp = tonumber(s.set_point and s.set_point.heating_set_point)
    local cool = tonumber(s.set_point and s.set_point.cooling_set_point)
    local temp = tonumber(s.temperatures and s.temperatures.indoor)
    local spValid = sp and cool and sp == cool and sp >= 16 and sp <= 32
    self:updateProperty("thermostatMode", power and FB_MODE[mode] or "Off")
    if temp then
        self:updateProperty("temperature", temp)
        if self.roomTempChild then self.roomTempChild:updateProperty("value", temp) end
    end
    if spValid then
        self:updateProperty("heatingThermostatSetpoint", sp)
        self:updateProperty("coolingThermostatSetpoint", sp)
        self:updateProperty("autoThermostatSetpoint", sp)
        self:updateProperty("targetTemperature", sp)
    end
    local speeds = s.fan_speed or {}
    local speed = mode == "HEAT" and speeds.heating_fan_speed or speeds.cooling_fan_speed
    self:setFanLabel("Fan: " .. (FAN_LABEL[speed] or "-"))
    if self.fanChild then
        if not power then
            self.fanChild:updateProperty("value", 0)
        elseif FAN_PCT[speed] then
            self.fanChild:updateProperty("value", FAN_PCT[speed])
        end
    end
    if self.dryChild then self.dryChild:updateProperty("value", power and mode == "DRY" and 1 or 0) end
    if self.fanOnlyChild then self.fanOnlyChild:updateProperty("value", power and mode == "FAN" and 1 or 0) end
    local filter = s.clean_filter_indicator and s.clean_filter_indicator.clean_filter_indicator
    if self.filterChild and type(filter) == "boolean" then
        self.filterChild:updateProperty("value", filter)
    end
    local disp = power and DISPLAY[mode] or "Off"
    local age = tonumber(data.age_seconds) or 0
    self:setStatus(string.format("Local | %s | Room %s | %.0fs",
        disp, temp and (tostring(temp) .. "°C") or "-", age) .. (spValid and "" or " | Setpoint unavailable"))
    self:setModeLog(power and (mode == "DRY" or mode == "FAN") and disp .. " active" or "")
    self.lastStatus = s
    self:markAvailable()
    return true
end

function QuickApp:readLocked(done)
    self:request("GET", "/status", nil, function(code, data)
        local ok = false
        local reason = "HTTP/status " .. tostring(code)
        if code == 503 then
            reason = "Madoka"
            if type(data) == "table" and type(data.error) == "string" then
                reason = reason .. ": " .. data.error
            end
        elseif code == 200 and type(data) == "table" then
            local success, applied = pcall(function() return self:applyStatus(data) end)
            ok = success and applied
            if not success then
                self:warning("Status application failed: " .. tostring(applied))
                reason = "QA status update"
            elseif not applied then
                reason = "Invalid device status"
            end
        end
        if not ok then
            self:handleReadFailure(reason, code == 401 or code == 403 or code == 404)
        end
        self.busy = false
        if done then done(ok) end
        self:drain()
    end)
end

function QuickApp:refreshDevice(cb)
    if not self.http or #self.token < 32 or self.busy then
        if cb then cb(false) end
        return
    end
    self.busy = true
    self:readLocked(cb)
end

function QuickApp:enqueue(path, payload)
    if not self.online then self:warning("Madoka unavailable; command discarded"); return end
    if #self.pending >= 6 then self:warning("Command queue full"); return end
    -- Replace successive unsent setpoint/fan requests, but never reorder mode requests.
    local last = self.pending[#self.pending]
    if last and last.path == path and (path == "/setpoint" or path == "/fan") then
        last.payload = payload
    else
        table.insert(self.pending, {path=path, payload=payload})
    end
    self:drain()
end

function QuickApp:drain()
    if self.busy or not self.online or #self.pending == 0 then return end
    local item = table.remove(self.pending, 1)
    self.busy = true
    self:request("POST", item.path, item.payload, function(code, data)
        if code ~= 200 or type(data) ~= "table" or data.verified ~= true then
            self.pending = {}
            self:warning("Command not confirmed: " .. tostring(code) .. " " .. tostring(type(data) == "table" and data.error or ""))
        end
        -- Always read back actual state; never retry a write automatically.
        self:readLocked()
    end)
end

function QuickApp:setThermostatMode(mode)
    local m = API_MODE[mode]
    if m then self:enqueue("/mode", {mode=m}) end
end

function QuickApp:setSharedTemperature(v)
    v = tonumber(v)
    if not v or v < 16 or v > 32 then self:warning("Temperature must be 16-32°C"); return end
    self:enqueue("/setpoint", {temperature=math.floor(v+0.5)})
end
function QuickApp:setHeatingThermostatSetpoint(v) self:setSharedTemperature(v) end
function QuickApp:setCoolingThermostatSetpoint(v) self:setSharedTemperature(v) end
function QuickApp:setAutoThermostatSetpoint(v) self:setSharedTemperature(v) end
function QuickApp:setTargetTemperature(v) self:setSharedTemperature(v) end

function QuickApp:setSpecialMode(key, on)
    local mode = key == "dry" and "DRY" or key == "fanOnly" and "FAN" or nil
    if not mode then return end
    if on then
        self:enqueue("/mode", {mode=mode})
    elseif self.lastStatus and self.lastStatus.operation_mode.operation_mode == mode and self.lastStatus.power_state.turn_on then
        self:enqueue("/mode", {mode="OFF"})
    else
        self:refreshDevice()
    end
end

function QuickApp:setFanLevel(level)
    local speed = ({[1]="LOW",[2]="MID",[3]="HIGH"})[tonumber(level)]
    if speed then self:enqueue("/fan", {speed=speed}) end
end
function QuickApp:setFanFromPercent(pct)
    pct = tonumber(pct)
    if not pct or pct <= 0 then
        self:warning("Use thermostat Off to stop HVAC")
        self:refreshDevice()
        return
    end
    self:setFanLevel(pct <= 45 and 1 or pct <= 80 and 2 or 3)
end
function QuickApp:fanLow() self:setFanLevel(1) end
function QuickApp:fanMedium() self:setFanLevel(2) end
function QuickApp:fanHigh() self:setFanLevel(3) end
function QuickApp:fanAuto() self:enqueue("/fan", {speed="AUTO"}) end
function QuickApp:forceRefresh() self:refreshDevice() end
