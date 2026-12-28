--!nonstrict
-- Cybermap stream service.
--
-- Owns the companion renderer lifecycle: writes the effective plugin settings
-- to <pluginDataDir>/config.json, launches the process through scripts/launch.sh
-- (which replaces any previous instance), and stops it when the plugin is
-- disabled, uninstalled or Noctalia shuts down. A light watchdog restarts the
-- renderer if it exits unexpectedly.

local pluginDir = noctalia.pluginDir()
local dataDir = noctalia.pluginDataDir()
local configPath = dataDir .. "/config.json"
local pidPath = dataDir .. "/cybermap.pid"
local logPath = dataDir .. "/cybermap.log"
local geoipPath = dataDir .. "/geoip/dbip-city-lite.mmdb"

local starting = false
local notifiedFailure = false
local notifiedGeoip = false

local function shellQuote(value)
  return "'" .. tostring(value):gsub("'", "'\\''") .. "'"
end

local function cfg(key, fallback)
  local value = noctalia.getConfig(key)
  if value == nil then
    return fallback
  end
  return value
end

local function buildConfig()
  return {
    fps = tonumber(cfg("fps", 30)) or 30,
    palette = tostring(cfg("palette", "netrunner")),
    motion = tostring(cfg("motion", "normal")),
    demo_mode = cfg("demo_mode", false) == true,
    show_feed = cfg("show_feed", true) == true,
    show_grid = cfg("show_grid", true) == true,
    show_day_night = cfg("show_day_night", true) == true,
    scanlines = cfg("scanlines", true) == true,
    home_label = tostring(cfg("home_label", "FRANKFURT // DE")),
    home_lat = tonumber(cfg("home_lat", 50.1109)) or 50.1109,
    home_lon = tonumber(cfg("home_lon", 8.6821)) or 8.6821,
  }
end

local function writeConfig()
  local payload = noctalia.json.encode(buildConfig())
  if payload then
    noctalia.writeFile(configPath, payload)
  end
end

local function launch(reason)
  if starting then
    return
  end
  starting = true
  local cmd = "bash " .. shellQuote(pluginDir .. "/scripts/launch.sh")
    .. " " .. shellQuote(pluginDir)
    .. " " .. shellQuote(dataDir)
  local accepted = noctalia.runAsync(cmd, function(result)
    starting = false
    if result and result.exitCode ~= 0 then
      noctalia.log("cybermap: launch failed (" .. tostring(reason) .. "): " .. tostring(result.stderr or ""))
      if not notifiedFailure then
        notifiedFailure = true
        noctalia.notifyError(noctalia.tr("notify.stream_failed", { path = logPath }))
      end
    end
  end, 30000)
  if not accepted then
    starting = false
  end
end

local function start()
  writeConfig()
  if not noctalia.fileExists(geoipPath) and not notifiedGeoip then
    notifiedGeoip = true
    noctalia.log("cybermap: GeoIP database missing at " .. geoipPath)
    noctalia.notify(noctalia.tr("notify.geoip_missing"))
  end
  launch("start")
end

local function isAlive(callback)
  noctalia.runAsync("test -f " .. shellQuote(pidPath) .. " && kill -0 \"$(cat " .. shellQuote(pidPath) .. ")\" 2>/dev/null", function(result)
    callback(result ~= nil and result.exitCode == 0)
  end, 2500)
end

start()
noctalia.setUpdateInterval(10000)

function update()
  if starting then
    return
  end
  isAlive(function(alive)
    if not alive then
      noctalia.log("cybermap: renderer not running, restarting")
      launch("watchdog")
    end
  end)
end

function onExit(_signal, reason)
  -- A reload is immediately followed by a fresh service runtime whose launch
  -- script replaces the old renderer; do not race it with an async stop.
  if reason == "reload" then
    return
  end
  noctalia.runAsync("bash " .. shellQuote(pluginDir .. "/scripts/stop.sh")
    .. " " .. shellQuote(dataDir))
end
