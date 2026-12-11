local config = ...

local function tracker(ctx, command, generation, url)
  if ctx.server then
    error("Copilot PRs only supports sessions on this Mac", 0)
  end
  if not ctx.block_id then
    error("Focus a terminal running Copilot first", 0)
  end
  local argv = { config.python, config.script, command, config.server, ctx.block_id }
  if generation then
    argv[#argv + 1] = generation
    argv[#argv + 1] = url
  end
  local result, err = rex.exec(argv, { timeout = 9 })
  if not result then error(err, 0) end
  if not result.ok then error(result.stderr, 0) end
  return rex.json.decode(result.stdout)
end

local function pick(options)
  local id, reason, detail = rex.ui.pick(options)
  if id == nil and reason ~= "cancelled" then
    error(detail or reason or "Could not show the PR picker", 0)
  end
  return id
end

rex.action{
  name = "copilot_prs",
  title = "Copilot PRs",
  run = function(ctx)
    if not ctx.client_id then error("Open Copilot PRs from a connected Rex app", 0) end
    local result = tracker(ctx, "rex-list")
    local items = {}
    for _, pr in ipairs(result.prs) do
      local ref = pr.repo .. "#" .. pr.number
      local title = (pr.title or ""):gsub("%c", " ")
      items[#items + 1] = {
        id = "https://github.com/" .. pr.repo .. "/pull/" .. pr.number,
        title = title == "" and ref or ref .. "  " .. title,
        subtitle = (pr.head or ""):gsub("%c", " "),
        detail = pr.status or "unknown",
        icon = "branch",
      }
    end
    if #items == 0 then
      pick{ title = "No tracked PRs", items = { "OK" } }
      return
    end
    local url = pick{ title = "Copilot PRs", placeholder = "Filter pull requests", items = items }
    if not url then return end
    local selected = tracker(ctx, "rex-validate", result.generation, url)
    rex.client.queue("client.url.open", { url = selected.url })
  end,
}

rex.action{
  name = "copilot_prs_refresh",
  title = "Copilot PRs: Refresh",
  run = function(ctx)
    local result = tracker(ctx, "rex-refresh")
    if ctx.origin == "palette" or ctx.origin == "key" then
      pick{ title = result.message, items = { "OK" } }
    end
    return result
  end,
}
