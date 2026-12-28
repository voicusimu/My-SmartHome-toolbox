-- Hillhouse | Doorbell QA 428 + Coming Home v1.2
-- Replace main of EXISTING binary sensor QA 428; keep its type and ID.
-- Variables: welcomeState = {} (String, required for recovery).
-- Optional UI label: status_label; buttons: testWelcome / testComingHome / restoreNow.
local DAYPART_DEVICE = 426
local DURATION = 120 -- seconds
local RESPECT_EXTERNAL_CHANGES = true
-- Only add mappings verified on your actual HC3 devices. Example, if
-- device 374 consistently reports 4 after a command of 1:
-- [374] = {[1] = 4}
local REPORTED_LEVELS = {}
local CAMERA_DOORBELL_URL = "http://192.168.1.9:8558/doorbell?Intercom"
local BELL_PULSE_MS = 3000
local LIGHTS = {
    {id=471, name="Fence"},
    {id=374, name="Front"},
    {id=369, name="Back"}
}

local function level(value)
    -- HC3 may return numeric strings. 255/boolean/nil are not intensities.
    local v = tonumber(value)
    if v and v >= 0 and v <= 100 and v == math.floor(v) then return v end
end

local function same(a,b)
    -- Some dimmers report full brightness as 99 rather than 100.
    return a == b or (a and b and a >= 99 and b >= 99)
end

local function expectedLevel(id, requested)
    local map = REPORTED_LEVELS[id]
    return (map and map[requested]) or requested
end

local function readLevel(id)
    local ok, v = pcall(hub.getValue, id, "value")
    if not ok then return nil end
    return level(v)
end

-- Profiles keep the original dayPart logic, without dimming a light
-- that's already brighter. Both use a single welcome session.
local function targetFor(id, initial, part, profile)
    if id == 471 then
        local desired = 50
        if part >= 13 and part <= 16 then
            desired = profile == "Coming Home" and 75 or 100
        end
        return math.max(initial, desired)
    end
    if initial == 0 then return 1 end
    if part <= 3 then return math.max(initial,50) end
    if part <= 16 or profile == "Coming Home" then
        return math.max(initial,30)
    end
    return initial -- 17–18: Doorbell leaves already-on exterior lights
end

local function night(part)
    return part and part == math.floor(part) and
      ((part >= 1 and part <= 3) or (part >= 13 and part <= 18))
end

function QuickApp:status(text)
    self:debug(text)
    pcall(function() self:updateView("status_label","text",text) end)
end

function QuickApp:saveSession(s)
    local ok, err = pcall(function()
        self:setVariable("welcomeState", json.encode(s or {}))
    end)
    if not ok then self:error("Cannot save welcomeState; "..tostring(err)) end
    return ok
end

function QuickApp:applyLevel(id, value)
    local ok, err = pcall(function()
        if value == 0 then hub.call(id,"turnOff")
        else hub.call(id,"setValue",value) end
    end)
    if not ok then self:error("Light "..id..": "..tostring(err)) end
    return ok
end

function QuickApp:armTimer()
    self.generation = (self.generation or 0) + 1
    local token = self.generation
    local remaining = math.max(0, self.session.expires - os.time())
    self:status("Welcome active | "..(self.session.source or "Doorbell").." | Until "..os.date("%H:%M:%S", self.session.expires))
    hub.setTimeout(remaining * 1000, function()
        if self.session and self.generation == token then
            -- Protect against a timer fired prematurely or an adjusted clock.
            if os.time() < self.session.expires then self:armTimer()
            else self:restoreNow() end
        end
    end)
end

function QuickApp:restoreNow()
    if not self.session then self:status("Idle | Nothing to restore"); return end
    self.generation = (self.generation or 0) + 1
    local session = self.session
    local keep = {}
    local restored, skipped = 0, 0
    local verify = {}
    for _, row in ipairs(session.lights) do
        if row.released then
            skipped = skipped + 1
        elseif not same(row.initial,row.target) then
            local current = readLevel(row.id)
            if current == nil then
                -- Unknown state: don't blindly overwrite a manual action.
                keep[#keep+1] = row
                self:warning(row.name..": reading failed; retrying")
            elseif same(current,row.initial) then
                -- Already at the original brightness; no write necessary.
                restored = restored + 1
            elseif RESPECT_EXTERNAL_CHANGES and not same(current,expectedLevel(row.id,row.target))
                and not (row.previousTarget and same(current,expectedLevel(row.id,row.previousTarget))) then
                self:debug(row.name..": differs from expected "..expectedLevel(row.id,row.target)
                    .."%; leaving at "..current.."% (external change or normalized report)")
                skipped = skipped + 1
            elseif self:applyLevel(row.id,row.initial) then
                restored = restored + 1
                verify[#verify+1] = row
            else
                keep[#keep+1] = row
            end
        end
    end
    if #verify > 0 then
        local token = self.generation
        hub.setTimeout(5000, function()
            -- Skip stale reports if a new welcome cycle has started.
            if self.generation ~= token then return end
            for _, row in ipairs(verify) do
                local actual = readLevel(row.id)
                local expected = expectedLevel(row.id,row.initial)
                if same(actual,expected) then
                    self:debug(row.name.." restore confirmed: "..tostring(actual).."%")
                else
                    self:warning(row.name.." restore not confirmed: expected "..expected
                        .."%, reported "..tostring(actual).."% (check device or external change)")
                end
            end
        end)
    end
    if #keep > 0 then
        -- A failed read or transport call is retried at most three times.
        local tries = (session.retries or 0) + 1
        if tries <= 3 then
            self.session = {expires=os.time()+10, lights=keep, retries=tries, source=session.source}
            self:saveSession(self.session)
            self:armTimer()
            return
        end
        self:error("Restore incomplete; check light states manually.")
    end
    self.session = nil
    self:saveSession(nil)
    self:status("Idle | Restore commands: "..restored.." | External: "..skipped
        ..(#keep > 0 and " | CHECK LIGHTS" or ""))
end

-- Shared session: the first event snapshots each light exactly once.
-- Later events extend the deadline and may raise a confirmed, unchanged
-- target; never lower it or overwrite a manually changed light.
function QuickApp:startWelcome(part, profile)
    if not self.ready then self:error("Welcome QA not ready; check welcomeState"); return end
    profile = profile == "Coming Home" and "Coming Home" or "Doorbell"
    local now = os.time()
    local s, changes = nil, {}
    if self.session then
        if (self.session.retries or 0) > 0 then
            self:warning("Restore pending; not starting another cycle")
            return
        end
        s = {expires=now+DURATION, lights={}, retries=0, source=profile}
        for _, previous in ipairs(self.session.lights) do
            local row = {}
            for k,v in pairs(previous) do row[k]=v end
            s.lights[#s.lights+1] = row
            if night(part) and not row.released then
                local desired = targetFor(row.id,row.initial,part,profile)
                if desired>row.target and not same(desired,row.target) then
                    local actual = readLevel(row.id)
                    if actual and (not RESPECT_EXTERNAL_CHANGES
                            or same(actual,expectedLevel(row.id,row.target))) then
                        -- If a stronger write fails or the QA restarts during
                        -- it, the previous confirmed automation level is
                        -- also eligible for restoration until verified.
                        row.previousTarget = row.target
                        row.target = desired
                        row.commandAt = now
                        changes[#changes+1] = row
                    elseif actual and RESPECT_EXTERNAL_CHANGES then
                        -- During a recent transition the report may lag.
                        -- Don't issue a stronger command over an uncertain state.
                        if row.previousTarget and same(actual,expectedLevel(row.id,row.previousTarget)) then
                            self:warning(row.name..": previous welcome level still reported; not raising again")
                        elseif not row.commandAt or now-row.commandAt>=5 then
                            row.released = true
                            self:debug(row.name..": external change; not raising or restoring")
                        else
                            self:warning(row.name..": waiting for settled dimmer report; not raising")
                        end
                    else
                        self:warning(row.name..": cannot confirm current level; not raising")
                    end
                end
            end
        end
    else
        if not night(part) then
            self:status("Idle | Daylight or unknown dayPart; no lighting change")
            return
        end
        s = {expires=now+DURATION, lights={}, retries=0, source=profile}
        for _, light in ipairs(LIGHTS) do
            local initial = readLevel(light.id)
            if initial == nil then
                self:warning(light.name..": invalid/missing level; skipping")
            else
                local target = targetFor(light.id,initial,part,profile)
                local row = {id=light.id,name=light.name,initial=initial,target=target}
                s.lights[#s.lights+1] = row
                if not same(initial,target) then
                    row.commandAt=now
                    changes[#changes+1] = row
                end
            end
        end
        if #changes == 0 then self:status("Idle | No lights need a change"); return end
    end
    -- Persist before any physical command. No unrecorded activation.
    if not self:saveSession(s) then return end
    self.session = s
    local failed = false
    for _, row in ipairs(changes) do
        self:debug(row.name..": "..row.initial.."% -> "..row.target.."%")
        if not self:applyLevel(row.id,row.target) then
            -- A transport error may be ambiguous. Retain the requested
            -- target and report it; restoration remains readback-guarded.
            failed = true
        end
    end
    if failed then self:warning("Welcome command not confirmed; check light states") end
    self:armTimer()
    hub.setTimeout(5000, function()
        if self.session ~= s then return end
        local dirty = false
        for _, row in ipairs(s.lights) do
            if not row.released and not same(row.initial,row.target) then
                local actual = readLevel(row.id)
                local expected = expectedLevel(row.id,row.target)
                self:debug(row.name.." welcome requested "..row.target.."% | reported "..tostring(actual).."%")
                if row.previousTarget and actual and same(actual,expected) then
                    row.previousTarget=nil
                    dirty=true
                elseif row.previousTarget and actual and same(actual,expectedLevel(row.id,row.previousTarget)) then
                    self:warning(row.name..": stronger level not yet confirmed; previous welcome level remains eligible for restore")
                elseif actual and not same(actual,expected) and not same(actual,row.initial) then
                    self:warning(row.name.." normalized level or external change; verify before adding a mapping")
                end
            end
        end
        if dirty then self:saveSession(s) end
    end)
end

function QuickApp:readDayPart()
    local ok, weather = pcall(function()
        return json.decode(hub.getValue(DAYPART_DEVICE,"userDescription"))
    end)
    return ok and type(weather) == "table" and tonumber(weather.dayPartIndex) or nil
end

function QuickApp:onDoorbell()
    self:startWelcome(self:readDayPart(), "Doorbell")
end

function QuickApp:testWelcome()
    -- Lights only, forced evening. No doorbell or push.
    self:startWelcome(13, "Doorbell")
end

function QuickApp:testComingHome()
    -- Lights only, forced evening. No doorbell or garage push.
    self:startWelcome(13, "Coming Home")
end

function QuickApp:initWelcome()
    self.generation = 0
    self.session = nil
    self.ready = false
    local ok, s = pcall(function()
        local raw = self:getVariable("welcomeState")
        if raw == nil or raw == "" then return {} end
        return json.decode(raw)
    end)
    if not ok or type(s) ~= "table" then
        self:error("Invalid welcomeState. Inspect the lights and reset variable to {}.")
        return
    end
    if not s.expires and not s.lights then self.ready=true; self:status("Idle | Armed"); return end
    -- Validate stored state before it can command any device.
    local valid = type(s.expires)=="number" and s.expires==math.floor(s.expires)
        and s.expires>0 and s.expires<=os.time()+DURATION+10
        and type(s.lights)=="table" and #s.lights>=1 and #s.lights<=#LIGHTS
        and type(s.retries)=="number" and s.retries>=0 and s.retries<=3
        and (s.source==nil or s.source=="Doorbell" or s.source=="Coming Home")
    local seen = {}
    if valid then
        for _, row in ipairs(s.lights) do
            local known = false
            if type(row)=="table" then
                for _, light in ipairs(LIGHTS) do
                    if row.id==light.id and row.name==light.name then known=true end
                end
            end
            if not known or seen[row.id] or type(row.initial)~="number"
                or type(row.target)~="number" or not level(row.initial) or not level(row.target)
                or row.target < row.initial
                or (row.released~=nil and type(row.released)~="boolean")
                or (row.commandAt~=nil and type(row.commandAt)~="number")
                or (row.previousTarget~=nil and (type(row.previousTarget)~="number"
                    or not level(row.previousTarget) or row.previousTarget<row.initial
                    or row.previousTarget>=row.target)) then valid=false; break end
            seen[row.id]=true
        end
    end
    if not valid then
        self:error("Invalid saved welcome cycle. Inspect lights and reset welcomeState to {}.")
        return
    end
    self.session=s
    self.ready=true
    self:debug("Recovered pending welcome cycle")
    if os.time()>=s.expires then self:restoreNow() else self:armTimer() end
end

-- Doorbell functions: preserve the old QA 428 binary sensor and camera event.
-- The old test/bell button can continue to call triggerBell() directly.
function QuickApp:triggerBell()
    self.bellGeneration = (self.bellGeneration or 0) + 1
    local token = self.bellGeneration
    self:updateProperty("value", true)
    self:trace("Bell activated")
    -- Old callbacks cannot prematurely reset a newer pulse.
    hub.setTimeout(BELL_PULSE_MS, function()
        if self.bellGeneration == token then
            self:updateProperty("value", false)
            self:trace("Bell de-activated")
        end
    end)
    -- Same local HTTP endpoint, every ring, even if the binary sensor
    -- is already active. A failed HTTP request cannot block the timer.
    if not self.http then self.http = net.HTTPClient() end
    self.http:request(CAMERA_DOORBELL_URL, {
        options={method="GET", timeout=3000},
        success=function(response)
            self:debug("Camera Doorbell HTTP: "..tostring(response.status))
        end,
        error=function(err)
            self:error("Camera Doorbell: "..tostring(err))
        end
    })
end

function QuickApp:sendIntercomPush()
    api.post("/mobile/push", {
        message="Do you want to open the door?\n(longpress me to select answer)",
        title="Someone is ringing",
        mobileDevices={2},
        data={actionName="openDoor1",deviceId=422},
        action="RunAction",category="YES_NO",service="Device"
    })
end

function QuickApp:onIntercomCall()
    -- This is the single entry point from the existing Intercom scene.
    -- Isolate actions so a failure in one cannot suppress the others.
    local function safe(name, fn)
        local ok, err=pcall(fn)
        if not ok then self:error(name..": "..tostring(err)) end
    end
    safe("Doorbell", function() self:triggerBell() end)
    safe("Welcome", function() self:onDoorbell() end)
    safe("Push", function() self:sendIntercomPush() end)
end

function QuickApp:sendComingHomePush()
    -- Offer the original action; never open the garage automatically.
    api.post("/mobile/push", {
        mobileDevices={670,673},
        data={deviceId=277,actionName="open"},
        message="Open the garage?",
        category="RUN_CANCEL",title="Coming home?",
        service="Device",action="RunAction"
    })
end

function QuickApp:onComingHome()
    -- Distinct entry: no binary pulse and no Camera FFmpeg HTTP request.
    local ok,err = pcall(function()
        self:startWelcome(self:readDayPart(),"Coming Home")
    end)
    if not ok then self:error("Coming Home welcome: "..tostring(err)) end
    ok,err = pcall(function() self:sendComingHomePush() end)
    if not ok then self:error("Coming Home push: "..tostring(err)) end
end

function QuickApp:onInit()
    self:debug("Doorbell QA initialized")
    self.bellGeneration=0
    self:updateProperty("value",false)
    self.http=net.HTTPClient()
    local ok,err=pcall(function() self:initWelcome() end)
    if not ok then
        self.ready=false
        self:error("Welcome initialization: "..tostring(err))
    end
end
