-- Expects `payload` (decoded JSON) and, for the place phase, `data` (base64 model bytes).
local Http = game:GetService("HttpService")
local Encoding = game:GetService("EncodingService")
local Serializer = game:GetService("SerializationService")
local Reflection = game:GetService("ReflectionService")
local LIMIT = 50

local function resolve(path)
	local instance = game
	for _, name in path do
		local match
		for _, child in instance:GetChildren() do
			if child.Name == name then
				assert(not match, "Ambiguous path: " .. table.concat(path, "/"))
				match = child
			end
		end
		assert(match, "Missing path: " .. table.concat(path, "/"))
		instance = match
	end
	return instance
end

local function pathOf(instance)
	local parts = {}
	while instance and instance ~= game do
		table.insert(parts, 1, instance.Name)
		instance = instance.Parent
	end
	return parts
end

local store = shared.__FoundryTransfers or {}
shared.__FoundryTransfers = store
for key, entry in store do
	if os.clock() - entry.created >= 120 then
		store[key] = nil
	end
end

if payload.phase == "chunk" then
	local entry = store[payload.token]
	assert(entry, "Transfer data expired; run the transfer again")
	local block = string.sub(entry.data, payload.offset + 1, payload.offset + 96000)
	local nextOffset = payload.offset + #block
	local done = nextOffset >= #entry.data
	if done then
		store[payload.token] = nil
	end
	return Http:JSONEncode({ block = block, next_offset = nextOffset, done = done })
end

if payload.phase == "check" or payload.phase == "place" then
	local parents = {}
	local conflicts = {}
	local batch = {}
	for index, parentPath in payload.parents do
		local parent = resolve(parentPath)
		parents[index] = parent
		local name = payload.names[index]
		batch[parent] = batch[parent] or {}
		if parent:FindFirstChild(name) or batch[parent][name] then
			table.insert(conflicts, { parent = parentPath, name = name })
		end
		batch[parent][name] = true
	end
	local result = { game_id = game.GameId, conflicts = conflicts }
	if payload.phase == "check" then
		return Http:JSONEncode(result)
	end
	if #conflicts > 0 and payload.conflict == "fail" then
		error("Target already has " .. #conflicts .. " object(s) with the same name; pass conflict replace or rename")
	end
	local roots = Serializer:DeserializeInstancesAsync(Encoding:Base64Decode(buffer.fromstring(data)))
	assert(#roots == #parents, "Model root count changed during transfer")
	for index, root in roots do
		assert(root.Name == payload.names[index], "Model root order changed during transfer")
	end
	-- Collect what replace removes before anything moves, so new roots are never removed.
	local doomed = {}
	if payload.conflict == "replace" then
		for index, root in roots do
			for _, child in parents[index]:GetChildren() do
				if child.Name == root.Name then
					doomed[child] = true
				end
			end
		end
	end
	local ok, problem = pcall(function()
		for index, root in roots do
			local parent = parents[index]
			if payload.conflict == "rename" and parent:FindFirstChild(root.Name) then
				local base, suffix = root.Name, 2
				while parent:FindFirstChild(base .. " (" .. suffix .. ")") do
					suffix += 1
				end
				root.Name = base .. " (" .. suffix .. ")"
			end
			root.Parent = parent
		end
	end)
	if not ok then
		for _, root in roots do
			root:Destroy()
		end
		error("Transfer placed nothing: " .. tostring(problem))
	end
	local replaced = 0
	for child in doomed do
		child:Destroy()
		replaced += 1
	end
	local placed = {}
	for _, root in roots do
		table.insert(placed, { path = pathOf(root), class = root.ClassName })
	end
	result.placed = placed
	result.replaced = replaced
	return Http:JSONEncode(result)
end

assert(payload.phase == "capture", "Unknown transfer phase")
local roots, names, parents = {}, {}, {}
for index, path in payload.paths do
	local root = resolve(path)
	assert(
		root.Parent ~= game,
		"Services cannot be transferred; select objects inside them: " .. table.concat(path, "/")
	)
	assert(root.Archivable, "Not archivable: " .. table.concat(path, "/"))
	roots[index] = root
	names[index] = root.Name
	parents[index] = pathOf(root.Parent)
end

local inside, list, dropped = {}, {}, {}
local droppedCount = 0
local function visit(instance)
	if not instance.Archivable then
		droppedCount += 1
		if #dropped < LIMIT then
			table.insert(dropped, pathOf(instance))
		end
		return
	end
	inside[instance] = true
	table.insert(list, instance)
	for _, child in instance:GetChildren() do
		visit(child)
	end
end
for _, root in roots do
	visit(root)
end

local refCache = {}
local function refProperties(className)
	local cached = refCache[className]
	if cached then
		return cached
	end
	cached = {}
	pcall(function()
		for _, property in Reflection:GetPropertiesOfClass(className) do
			if property.Type.EngineType == "RefType" and property.Serialized and property.Name ~= "Parent" then
				table.insert(cached, property.Name)
			end
		end
	end)
	refCache[className] = cached
	return cached
end
local function read(instance, name)
	return instance[name]
end

local moduleNames = {}
for _, instance in list do
	if instance:IsA("ModuleScript") then
		moduleNames[instance.Name] = true
	end
end

local brokenRefs, externalRequires, assets = {}, {}, {}
local brokenCount, requireCount = 0, 0
local seenAssets = {}
for _, instance in list do
	for _, name in refProperties(instance.ClassName) do
		local ok, value = pcall(read, instance, name)
		if ok and typeof(value) == "Instance" and not inside[value] then
			brokenCount += 1
			if #brokenRefs < LIMIT then
				table.insert(brokenRefs, { path = pathOf(instance), property = name, target = pathOf(value) })
			end
		end
	end
	if instance:IsA("LuaSourceContainer") then
		local ok, source = pcall(read, instance, "Source")
		if ok then
			for expression in string.gmatch(source, "require%s*(%b())") do
				local inner = string.sub(expression, 2, -2)
				local last = string.match(inner, "[\"']([^\"']+)[\"']%s*[%]%)]?%s*$")
					or string.match(inner, "([%w_]+)%s*$")
				if not (last and moduleNames[last]) then
					requireCount += 1
					if #externalRequires < LIMIT then
						table.insert(externalRequires, { path = pathOf(instance), require = string.sub(inner, 1, 160) })
					end
				end
			end
		end
	end
	local asset
	if instance:IsA("Animation") then
		asset = instance.AnimationId
	elseif instance:IsA("Sound") then
		asset = instance.SoundId
	elseif instance:IsA("AudioPlayer") then
		local ok, value = pcall(read, instance, "Asset")
		asset = ok and value or nil
	end
	if type(asset) == "string" and asset ~= "" and not seenAssets[asset] then
		seenAssets[asset] = true
		if #assets < LIMIT then
			table.insert(assets, { path = pathOf(instance), class = instance.ClassName, asset = asset })
		end
	end
end

local result = {
	game_id = game.GameId,
	names = names,
	parents = parents,
	instances = #list,
	report = {
		broken_references = brokenRefs,
		broken_reference_count = brokenCount,
		external_requires = externalRequires,
		external_require_count = requireCount,
		permission_assets = assets,
		dropped_not_archivable = dropped,
		dropped_not_archivable_count = droppedCount,
	},
}
-- Studio truncates results near 100,000 characters: shorten the sample lists until the report fits.
local lists = { brokenRefs, externalRequires, assets, dropped }
while #Http:JSONEncode(result) > 90000 do
	local longest = lists[1]
	for _, entries in lists do
		if #entries > #longest then
			longest = entries
		end
	end
	assert(#longest > 0, "Transfer report too large")
	table.remove(longest)
end
if payload.serialize then
	local bytes = Serializer:SerializeInstancesAsync(roots)
	assert(buffer.len(bytes) <= 10000000, "Transfer exceeds the 10 MB model limit")
	local encoded = buffer.tostring(Encoding:Base64Encode(bytes))
	local token = Http:GenerateGUID(false)
	store[token] = { data = encoded, created = os.clock() }
	result.token = token
	result.bytes = buffer.len(bytes)
	result.length = #encoded
end
return Http:JSONEncode(result)
