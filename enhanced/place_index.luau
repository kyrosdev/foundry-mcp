-- Builds a flat index of the open place for extra_place_index. Prefixed by
-- game_tools.py with `local payload = ...`. Two modes:
--   payload.mode == "build": walk the place, keep the rows in `shared` and return the count.
--   payload.mode == "chunk": return {next, rows} from row `first`, under payload.budget
--   characters (Studio cuts replies at 100k); the last chunk frees the rows.
-- Chunks split by row, and texts are cut on character boundaries, so JSON stays valid UTF-8.
local HttpService = game:GetService("HttpService")

if payload.mode == "chunk" then
	local store = shared.__FoundryPlaceIndex or {}
	local rows = assert(store[payload.token], "Index expired. Build it again.")
	local piece, size, index = {}, 0, payload.first
	while index <= #rows do
		local ok, encoded = pcall(HttpService.JSONEncode, HttpService, rows[index])
		if not ok then
			-- Names with invalid UTF-8 cannot be encoded: keep the row, drop its texts.
			rows[index] = { rows[index][1], "<unreadable name>", rows[index][3], "" }
			encoded = HttpService:JSONEncode(rows[index])
		end
		local length = #encoded + 1
		if #piece > 0 and size + length > payload.budget then
			break
		end
		table.insert(piece, rows[index])
		size += length
		index += 1
	end
	if index > #rows then
		store[payload.token] = nil
	end
	return HttpService:JSONEncode({ next = index, rows = piece })
end

-- One index at a time: a new build frees rows left by an interrupted transfer.
shared.__FoundryPlaceIndex = {}
local store = shared.__FoundryPlaceIndex

-- Services with only engine, editor or plugin content.
local SKIP = {
	CoreGui = true,
	CorePackages = true,
	RobloxPluginGuiService = true,
	PluginGuiService = true,
	PluginDebugService = true,
	StudioData = true,
	Stats = true,
	NetworkClient = true,
	NetworkServer = true,
	Selection = true,
	ChangeHistoryService = true,
	DebuggerManager = true,
	ScriptEditorService = true,
	VisualizationModeService = true,
	MemStorageService = true,
	ControllerService = true,
	GuiService = true,
	InsertService = true,
}

-- Asset ids and short texts worth matching. Read with pcall: classes differ by version.
local PROPS = {
	Animation = { "AnimationId" },
	Sound = { "SoundId" },
	Decal = { "Texture" },
	Texture = { "Texture" },
	ParticleEmitter = { "Texture" },
	Beam = { "Texture" },
	Trail = { "Texture" },
	MeshPart = { "MeshId", "TextureID" },
	SpecialMesh = { "MeshId", "TextureId" },
	ImageLabel = { "Image" },
	ImageButton = { "Image" },
	TextLabel = { "Text" },
	TextButton = { "Text" },
	StringValue = { "Value" },
	ObjectValue = { "Value" },
	Shirt = { "ShirtTemplate" },
	Pants = { "PantsTemplate" },
}

-- Cut to at most `limit` bytes without splitting a multi-byte character.
local function cut(text, limit)
	if #text <= limit then
		return text
	end
	local stop = limit
	while stop > 0 and bit32.band(string.byte(text, stop + 1), 0xC0) == 0x80 do
		stop -= 1
	end
	return string.sub(text, 1, stop)
end

local function short(value)
	if typeof(value) == "Instance" then
		return cut(value:GetFullName(), 120)
	end
	return cut(tostring(value), 80)
end

local function describe(instance)
	local parts = {}
	local names = PROPS[instance.ClassName]
	if names then
		for _, name in names do
			local ok, value = pcall(function()
				return instance[name]
			end)
			if ok and value ~= nil and value ~= "" then
				table.insert(parts, name .. "=" .. short(value))
			end
		end
	end
	for name, value in instance:GetAttributes() do
		table.insert(parts, "@" .. name .. "=" .. short(value))
	end
	return cut(table.concat(parts, " "), 600)
end

local rows = {}
local visited = 0
local collapsed = 0
local limit = payload.max_instances
-- Siblings sharing a name and class (bones, mesh parts, welds) are kept up to this
-- many; the rest become one summary row so big models do not crowd out the place.
local REPEAT = 10

local function walk(instance, parentIndex)
	if #rows >= limit then
		return
	end
	table.insert(rows, { parentIndex, instance.Name, instance.ClassName, describe(instance) })
	local index = #rows
	visited += 1
	if visited % 3000 == 0 then
		task.wait()
	end
	local seen = {}
	local extra = {}
	for _, child in instance:GetChildren() do
		local key = child.Name .. "\0" .. child.ClassName
		local count = (seen[key] or 0) + 1
		seen[key] = count
		if count <= REPEAT then
			walk(child, index)
		elseif count == REPEAT + 1 then
			extra[key] = child
		end
	end
	for key, child in extra do
		local skipped = seen[key] - REPEAT
		collapsed += skipped
		if #rows < limit then
			table.insert(rows, {
				index,
				child.Name,
				child.ClassName,
				"+" .. skipped .. " more siblings with this name and class (not indexed)",
			})
		end
	end
end

-- Every readable service, smallest first, so one huge service cannot crowd out the rest.
local candidates = {}
for _, service in game:GetChildren() do
	local ok, total = pcall(function()
		return #service:GetDescendants()
	end)
	if ok and total > 0 and not SKIP[service.ClassName] then
		table.insert(candidates, { service = service, total = total })
	end
end
table.sort(candidates, function(a, b)
	return a.total < b.total
end)
local services = {}
for _, candidate in candidates do
	local before = #rows
	walk(candidate.service, 0)
	table.insert(services, {
		name = candidate.service.Name,
		indexed = #rows - before,
		descendants = candidate.total,
	})
end

store[payload.token] = rows
return HttpService:JSONEncode({
	token = payload.token,
	count = #rows,
	place_id = game.PlaceId,
	name = game.Name,
	truncated = #rows >= limit,
	collapsed = collapsed,
	services = services,
})
