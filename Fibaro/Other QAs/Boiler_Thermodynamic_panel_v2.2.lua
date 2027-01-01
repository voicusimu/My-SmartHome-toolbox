-- Hillhouse Energie QA89 v2.2 (native status labels only)
-- Commands ORIGINAL Solar / resistance switches, never bypasses hardware protections.
-- Review appliance's rating for 60 C electrical operation before deployment.
local ID = {solar=139, electric=140, water=134, weather=3, clouds=569,
            sun=426, gridImport=840, gridExport=841, battery=843, online=849}
local POLL = 18
local HYST = 2
local COMP_LIMIT = 52  -- Established normal operating target; avoid running compressor to 60 C.
local MAX_NORMAL = 53 -- Conservative until exact analogue model rating is verified.
local COMP_REST = 180 -- Additional software restart delay; hardware protection remains authoritative.
local PV_START = 2490 -- 2190 W nominal + 300 W margin; conservative even if a relay is already ON.
local PV_START_SEC = 90
local PV_STOP_SEC = 60
local PV_IMPORT_LIMIT = 300
local PV_BATT_LIMIT = 150
local VALID_MODE = {Off=true, Solar=true, Electric=true, Boost=true}

local function number(v)
    local x=tonumber(v)
    if x and x==x and math.abs(x)<math.huge then return x end
end
local function bool(v)
    if v==true or v=="true" or v==1 or v=="1" then return true end
    if v==false or v=="false" or v==0 or v=="0" then return false end
end
local function read(id, prop)
    local ok,v=pcall(hub.getValue,id,prop)
    if ok then return v end
end
local function reading(id, prop)
    if bool(read(id,"dead"))==true then return nil end
    return read(id,prop)
end
local function validTemp(x,lo,hi)
    return x and x>=lo and x<=hi
end
local function dateKey() return os.date("%Y-%m-%d") end
local function legDay()
    local d=os.date("*t").day
    return d==3 or d==9 or d==18 or d==27
end
local function tempText(v)
    return v and string.format("%.1f°C",v) or "?"
end
local function watts(v)
    return v and string.format("%.0f W",v) or "?"
end
local function demand(active,t,target)
    if active then return t<target end
    return t<=target-HYST
end
local function weatherMode(t,part,c,leg)
    if not validTemp(t,-70,70) then return nil,"Outdoor data unavailable" end
    local s,b,e=5,0,-5
    if leg then s,b,e=10,5,0 end
    if t>s then return "Solar","Above solar threshold" end
    if t<=e then return "Electric","Below electric threshold" end
    if not part or part%1~=0 or part<1 or part>18 then return nil,"DayPart unavailable" end
    local day=part>=7 and part<=14
    if day and not validTemp(c,0,100) then return nil,"Cloud data unavailable" end
    local sunny=day and c<30
    if t>b then return sunny and "Solar" or "Boost", sunny and "Clear daylight" or "Dark/cloudy" end
    return sunny and "Boost" or "Electric", sunny and "Clear daylight/cold" or "Dark/cloudy/cold"
end
local function safeVar(self,k)
    local ok,v=pcall(self.getVariable,self,k)
    if ok then return v end
end
local function variable(self,k,v)
    v=tostring(v)
    if tostring(safeVar(self,k))~=v then self:setVariable(k,v) end
end
local function publish(self, k, v)
    local current = read(self.id, k)

    if current == v then
        self.published[k] = v
        return
    end

    local ok, err = pcall(self.updateProperty, self, k, v)

    if ok then
        self.published[k] = v
    else
        self:warning("Property " .. k .. ": " .. tostring(err))
    end
end
local function view(self,k,p,v)
    local key=k.."/"..p
    if self.viewCache[key]~=v then
        local ok,err=pcall(self.updateView,self,k,p,v)
        if ok then self.viewCache[key]=v else self:warning("UI "..k..": "..tostring(err)) end
    end
end
local function switch(id,on)
    local ok,err=pcall(hub.call,id,on and "turnOn" or "turnOff")
    return ok and err~=false
end
function QuickApp:readInputs()
    local raw=reading(ID.sun,"userDescription")
    local part,partName
    if type(raw)=="string" then
        local ok,data=pcall(json.decode,raw)
        if ok and type(data)=="table" then
            part=number(data.dayPartIndex)
            partName=type(data.dayPart)=="string" and data.dayPart or nil
        end
    end
    return {
        temp=number(reading(ID.water,"value")),
        solar=bool(reading(ID.solar,"value")),
        electric=bool(reading(ID.electric,"value")),
        outside=number(reading(ID.weather,"Temperature")),
        clouds=number(reading(ID.clouds,"value")),
        part=part,partName=partName,
        export=number(reading(ID.gridExport,"value")),
        import=number(reading(ID.gridImport,"value")),
        battery=number(reading(ID.battery,"value")),
        online=bool(reading(ID.online,"value"))
    }
end

-- Preserve the actual observed relay status; an ON relay is a command,
-- not proof that the original thermostat allows current through the appliance.
function QuickApp:applyOutputs(s,solar,electric,now)
    local errorText
    -- Safety stops take precedence over restart delays. Unknown output states
    -- inhibit all starts until the next successful readback.
    if s.solar==nil or s.electric==nil then solar,electric=false,false end
    local stopped=false
    if not solar and s.solar~=false then
        if not switch(ID.solar,false) then errorText="Solar OFF command failed" end
        stopped=true
        self.compOffSince=now
    end
    if not electric and s.electric~=false then
        if not switch(ID.electric,false) then errorText="Electric OFF command failed" end
        stopped=true
    end
    if stopped then return errorText or "Waiting for relay readback" end
    if s.solar==false then
        if self.previousSolar~=false or not self.compOffSince then self.compOffSince=now end
    else
        self.compOffSince=nil
    end
    self.previousSolar=s.solar
    if solar and s.solar==false then
        if now-(self.compOffSince or now)<COMP_REST then
            errorText="Compressor restart delay"
        elseif not switch(ID.solar,true) then
            errorText="Solar ON command failed"
        end
    end
    if electric and s.electric==false then
        if not switch(ID.electric,true) then errorText="Electric ON command failed" end
    end
    return errorText
end
function QuickApp:resetPV(reason)
    self.pvActive=false
    self.pvStartSince=nil
    self.pvStopSince=nil
    self.pvReason=reason
end
function QuickApp:updatePV(s,eligible,now)
    if not eligible then self:resetPV("not eligible"); return false end
    if s.online~=true or not s.export or s.export<0 or not s.import or s.import<0
      or not s.battery or (s.export>0 and s.import>0) then
        self:resetPV("Deye data unavailable"); return false
    end
    local sign=number(safeVar(self,"battDischSign")) or 0
    -- Unknown sign: treat charging and discharge alike until sign verified.
    local draw=sign==1 and math.max(0,s.battery) or
               sign==-1 and math.max(0,-s.battery) or math.abs(s.battery)
    if not self.pvActive then
        if s.export>=PV_START and s.import<=50 and draw<=PV_BATT_LIMIT then
            self.pvStartSince=self.pvStartSince or now
            self.pvReason="Confirming surplus"
            if now-self.pvStartSince>=PV_START_SEC then
                self.pvActive=true; self.pvStartSince=nil; self.pvReason="Surplus confirmed"
            end
        else
            self.pvStartSince=nil; self.pvReason=draw>PV_BATT_LIMIT and "Battery flow" or "Waiting for export"
        end
    else
        -- Once load starts, residual export is expected to fall.
        -- Do not use export alone to detect loss of surplus.
        if s.solar==false and s.electric==false and s.export<PV_START then
            self:resetPV("No load; surplus no longer available")
        elseif s.import>PV_IMPORT_LIMIT or draw>PV_BATT_LIMIT then
            self.pvStopSince=self.pvStopSince or now
            self.pvReason="Checking import/battery"
            if now-self.pvStopSince>=PV_STOP_SEC then self:resetPV("Surplus lost") end
        else
            self.pvStopSince=nil; self.pvReason="Surplus active"
        end
    end
    return self.pvActive
end
function QuickApp:render(s,mode,target,reason,legState,issue)
    local solar,electric=bool(reading(ID.solar,"value")),bool(reading(ID.electric,"value"))
    local power,output
    if solar~=nil and electric~=nil then
        power=(solar and 390 or 0)+(electric and 1800 or 0)
        output=solar and (electric and "Both relays ON" or "Solar relay ON") or
            (electric and "Electric relay ON" or "Both relays OFF")
    else output="Relay readback unknown" end
    local auto=safeVar(self,"autoMode")=="true"
    local leg=safeVar(self,"legMode")=="true"
    local batteryText="?"
    if s.battery~=nil then
        local sign=number(safeVar(self,"battDischSign")) or 0
        if s.battery==0 then batteryText="Idle (0 W)"
        elseif sign==1 or sign==-1 then
            batteryText=(s.battery*sign>0 and "Discharging " or "Charging ")..watts(math.abs(s.battery))
        else batteryText=watts(s.battery).." (direction unknown)" end
    end
    -- Each row is a native QA label, not HTML or newline formatting.
    -- Preserve status_label as the first row; add the others in the QA editor.
    local rows={
        {"status_label", "Mode: "..(auto and "AUTO" or "MANUAL").." / "..mode},
        {"status_relays", "Relays: "..output},
        {"status_mid", "Mid temperature: "..tempText(s.temp)},
        {"status_target", "Target: "..tempText(target)},
        {"status_power", "Estimated power: "..(power and "~"..watts(power) or "?")},
        {"status_leg", "Anti-legionella: "..legState:gsub("^LEG: ","")},
        {"status_last", "Last mid target: "..tostring(safeVar(self,"legLastReach") or "-")},
        {"status_pv", "PV: "..tostring(self.pvReason or "-")},
        {"status_export", "Grid export: "..watts(s.export)},
        {"status_import", "Grid import: "..watts(s.import)},
        {"status_battery", "Battery: "..batteryText},
        {"status_outside", "Outside: "..tempText(s.outside)},
        {"status_day", "Day phase: "..tostring(s.partName or s.part or "?")},
        {"status_clouds", "Cloudiness: "..(s.clouds and string.format("%.0f%%",s.clouds) or "?")},
        {"status_reason", "Reason: "..reason..(issue and " | "..issue or "")}
    }
    for _,r in ipairs(rows) do view(self,r[1],"text",r[2]) end
    view(self,"auto_label","text","BOILER AUTO MODE: "..(auto and "ON" or "OFF"))
    view(self,"leg_label","text","BOILER ANTI-LEGIONELLA: "..(leg and "ON" or "OFF"))
    local baseSlider=auto and number(safeVar(self,"stdSetpoint")) or number(safeVar(self,"manualSp"))
    if baseSlider then view(self,"slider_temp","value",tostring(math.min(MAX_NORMAL,baseSlider))) end
    publish(self,"log",power and "~"..watts(power) or "Unknown")
    local key=mode.."|"..reason.."|"..legState.."|"..tostring(issue)
    if self.lastReason~=key then
        self:debug(key)
        self.lastReason=key
    end
end
function QuickApp:evaluate()
    local now=os.time()
    local s=self:readInputs()
    local auto=safeVar(self,"autoMode")=="true"
    local legEnabled=safeVar(self,"legMode")=="true"
    local standard=number(safeVar(self,"stdSetpoint"))
    local manual=number(safeVar(self,"manualSp"))
    local manualMode=safeVar(self,"manualMode")
    local legTarget=number(safeVar(self,"legSetpoint"))
    local pvTarget=number(safeVar(self,"pvSetpoint"))
    local scheduled=legEnabled and legDay()
    local legState=not legEnabled and "LEG: disabled" or (scheduled and "LEG: scheduled today" or "LEG: next 3/9/18/27")
    local mode,reason,target,solar,electric="Off","Manual Off",auto and standard or manual,false,false
    local validWater=validTemp(s.temp,0,100)
    local validNormal=validTemp(target,30,MAX_NORMAL)
    local manualOff=not auto and manualMode=="Off"
    local validRelays=s.solar~=nil and s.electric~=nil
    if not validWater or not validNormal or not validRelays or (not auto and not VALID_MODE[manualMode]) then
        reason=not validWater and "Water sensor unavailable" or not validRelays and "Relay readback unavailable" or "Invalid settings"
        self:resetPV(reason)
        if scheduled then legState="LEG: scheduled; blocked by fault" end
    elseif manualOff then
        self:resetPV("Manual Off")
        if scheduled then legState="LEG: scheduled; blocked by Off" end
    else
        if auto then mode,reason=weatherMode(s.outside,s.part,s.clouds,scheduled)
        else mode,reason=manualMode,"Manual selection" end
        -- Missing weather does not authorize an arbitrary additional heat source.
        if not mode then
            mode="Off"; self:resetPV(reason)
            if scheduled then legState="LEG: scheduled; weather fault" end
        elseif scheduled then
            self:resetPV("Legionella priority")
            if not validTemp(legTarget,standard or 52,60) then
                mode="Off"; reason="Invalid legionella target"; legState="LEG: invalid target"
            else
                target=legTarget
                legState="LEG: target requested"
                reason="Scheduled hygiene target; "..reason
                if s.temp>=target then
                    legState="LEG: target reached at mid sensor"
                    local prev=tostring(safeVar(self,"legLastReach") or "")
                    if prev:sub(1,10)~=dateKey() then
                        variable(self,"legLastReach",os.date("%Y-%m-%d %H:%M"))
                    end
                end
            end
        else
            if self:updatePV(s,auto and validTemp(pvTarget,standard or 52,MAX_NORMAL),now) then
                target=pvTarget
                -- PV adds heater, never overrides weather inhibition of compressor.
                mode=mode=="Electric" and "Electric" or "Boost"
                reason="PV surplus; "..reason
            end
        end
        if mode~="Off" then
            local useSolar=mode=="Solar" or mode=="Boost"
            local useElectric=mode=="Electric" or mode=="Boost"
            -- Hygiene always permits electrical completion; never asks compressor
            -- to heat water above its established normal operating limit.
            if scheduled then useElectric=useElectric or s.temp>=COMP_LIMIT-HYST end
            if mode=="Solar" and not scheduled and not self.pvActive then target=math.min(target,COMP_LIMIT) end
            solar=useSolar and demand(s.solar,s.temp,math.min(target,COMP_LIMIT))
            -- At the handover from compressor to electric, keep the same overall
            -- requested heat target, but do not start a relay solely because of an unknown value.
            electric=useElectric and demand(s.electric,s.temp,target)
            if scheduled and not solar and s.temp<target and s.temp>=COMP_LIMIT then
                electric=demand(s.electric,s.temp,target)
            end
            if s.temp>=target then solar,electric=false,false end
            -- If PV is active, avoid adding optional new load into a low-export state.
            -- Base heat and hygiene are not suppressed by grid constraints.
            if self.pvActive then
                local base=weatherMode(s.outside,s.part,s.clouds,false)
                local addSolar=solar and s.solar==false and base~="Solar" and base~="Boost"
                local addElectric=electric and s.electric==false and base~="Electric" and base~="Boost"
                if addSolar or addElectric then
                    local extra=(addSolar and 390 or 0)+(addElectric and 1800 or 0)
                    if s.export<extra+300 then
                        if addSolar then solar=false end
                        if addElectric then electric=false end
                        self.pvReason="Waiting for additional surplus"
                    end
                end
            end
        end
    end
    -- Mode displayed describes the requested profile, relay readback describes actual commands.
    local displayedMode=mode
    if mode~="Off" and scheduled then
        if solar and electric then displayedMode="Boost"
        elseif electric then displayedMode="Electric"
        elseif solar then displayedMode="Solar"
        elseif s.temp>=COMP_LIMIT and s.temp<target then displayedMode="Electric" end
    end
    local issue=self:applyOutputs(s,solar,electric,now)
    if target then variable(self,"setpoint",target) end
    publish(self,"thermostatMode",displayedMode)
    -- Only mirror native properties actually exposed by the existing QA type.
    if validWater and self.properties and self.properties.temperature~=nil then
        publish(self,"temperature",s.temp)
    end
    if target and self.properties and self.properties.heatingThermostatSetpoint~=nil then
        publish(self,"heatingThermostatSetpoint",target)
    end
    local ok,err=pcall(self.render,self,s,displayedMode,target,reason,legState,issue)
    if not ok then self:warning("Status rendering: "..tostring(err)) end
end
function QuickApp:safeEvaluate()
    if self.evaluating then return end
    self.evaluating=true
    local ok,err=pcall(self.evaluate,self)
    self.evaluating=false
    if not ok then
        self:resetPV("Controller error")
        local s=bool(read(ID.solar,"value")); local e=bool(read(ID.electric,"value"))
        if s~=false then switch(ID.solar,false); self.compOffSince=os.time() end
        if e~=false then switch(ID.electric,false) end
        self:warning("Evaluation failed: "..tostring(err))
        view(self,"status_label","text","FAULT: Control error")
        for _,id in ipairs({"status_relays","status_mid","status_target","status_power",
            "status_leg","status_last","status_pv","status_export","status_import",
            "status_battery","status_outside","status_day","status_clouds"}) do
            view(self,id,"text","")
        end
        view(self,"status_reason","text","OFF requested; verify relays")
    end
end
function QuickApp:loopActionForRefreshEverySecond()
    -- Arm exactly one successor, regardless of errors in evaluate/render.
    fibaro.setTimeout(POLL*1000,function() self:loopActionForRefreshEverySecond() end)
    self:safeEvaluate()
end

-- User actions: manual mode / manual target stop Auto; Off also blocks scheduled
-- hygiene until the user re-enables heating. Auto ON restores normal policy.
function QuickApp:manualModeAction(value)
    if not VALID_MODE[value] then self:warning("Unsupported mode"); return end
    variable(self,"manualMode",value)
    variable(self,"autoMode","false")
    if value=="Off" then self:resetPV("Manual Off") end
    self:safeEvaluate()
end
function QuickApp:setMode(v) self:manualModeAction(v) end
function QuickApp:setThermostatMode(v) self:manualModeAction(v) end
function QuickApp:setHeatingThermostatSetpoint(v)
    local x=number(v)
    if not validTemp(x,30,MAX_NORMAL) then self:warning("Manual setpoint outside 30-53 C"); return end
    if safeVar(self,"autoMode")=="true" then
        local active=read(self.id,"thermostatMode")
        if VALID_MODE[active] then variable(self,"manualMode",active) end
    end
    variable(self,"manualSp",x)
    variable(self,"autoMode","false")
    self:safeEvaluate()
end
function QuickApp:sliderChanged(event)
    if event and event.values then self:setHeatingThermostatSetpoint(event.values[1]) end
end
function QuickApp:autoOnBtnPressed()
    variable(self,"autoMode","true"); self:safeEvaluate()
end
function QuickApp:autoOffBtnPressed()
    local m=read(self.id,"thermostatMode")
    if VALID_MODE[m] then variable(self,"manualMode",m) end
    variable(self,"autoMode","false"); self:safeEvaluate()
end
function QuickApp:legOnBtnPressed() variable(self,"legMode","true"); self:safeEvaluate() end
function QuickApp:legOffBtnPressed() variable(self,"legMode","false"); self:safeEvaluate() end

function QuickApp:onInit()
    self.published={}; self.viewCache={}; self.evaluating=false
    self.compOffSince=os.time(); self.previousSolar=nil
    self:resetPV("Starting")
    self:updateProperty("supportedThermostatModes",{"Off","Solar","Electric","Boost"})
    view(self,"slider_temp","min","30"); view(self,"slider_temp","max",tostring(MAX_NORMAL))
    -- Required variables documented separately. Do not silently reset mode/target.
    self:loopActionForRefreshEverySecond()
end
