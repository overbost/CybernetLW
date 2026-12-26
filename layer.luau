--!nonstrict
-- Cybermap background layer: a full-screen, click-through layer-shell surface
-- on the background layer showing the RGBA pixel stream produced by the
-- companion process. Noctalia's own wallpaper stays untouched underneath.

local socketPath = noctalia.pluginDataDir() .. "/cybermap.sock"
local outputName = layer.outputName()

local function outputSize(connector)
  local found = nil
  for _, item in ipairs(noctalia.outputs() or {}) do
    if item.name == connector then
      found = item
      break
    end
  end
  if not found or not found.width or not found.height then
    return 1920, 1080
  end
  return math.max(1, math.floor(found.width)), math.max(1, math.floor(found.height))
end

local width, height = outputSize(outputName)

local function render()
  layer.render(ui.column({
    key = "cybermap-root",
    fill = "#14151a",
    flexGrow = 1,
    padding = 0,
    gap = 0,
    align = "stretch",
    justify = "center",
  }, {
    ui.pixelStream({
      key = "cybermap-stream",
      path = socketPath,
      width = width,
      height = height,
      fit = "cover",
    }),
  }))
end

render()
