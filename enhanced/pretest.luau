-- Facts for extra_pretest. Prefixed by test_tools.py with `local payload = ...`.
--   payload.mode == "scripts": FNV-1a hash of each requested script's Source.
--   payload.mode == "packages": compare each package with its latest published version.
local HttpService = game:GetService("HttpService")

local function fnv(text)
	-- 32-bit FNV-1a over the bytes, matching test_tools.fnv().
	-- 16777619 = 2^24 + 403; split the product so it stays exact in a double.
	local hash = 2166136261
	for i = 1, #text do
		hash = bit32.bxor(hash, string.byte(text, i))
		hash = (bit32.lshift(hash, 24) + hash * 403) % 4294967296
	end
	return hash
end

local function find(path)
	local current = game
	for _, name in path do
		current = current:FindFirstChild(name)
		if not current then
			return nil
		end
	end
	return current
end

if payload.mode == "scripts" then
	local out = {}
	for i, path in payload.paths do
		local target = find(path)
		if not target then
			out[i] = { state = "missing" }
		elseif not target:IsA("LuaSourceContainer") then
			out[i] = { state = "not_script", class = target.ClassName }
		else
			local ok, source = pcall(function()
				return target.Source
			end)
			if ok then
				source = string.gsub(source, "\r\n", "\n")
				out[i] = { state = "ok", class = target.ClassName, hash = fnv(source), length = #source }
			else
				out[i] = { state = "error", error = tostring(source) }
			end
		end
		if i % 50 == 0 then
			task.wait()
		end
	end
	return HttpService:JSONEncode(out)
end

assert(payload.mode == "packages", "Unknown mode")

-- A structural fingerprint: names, classes, attributes and common properties.
local PROPS = {
	"Size",
	"CFrame",
	"Color",
	"Transparency",
	"Material",
	"Texture",
	"TextureId",
	"MeshId",
	"Rate",
	"Lifetime",
	"Speed",
	"Enabled",
	"Value",
	"SoundId",
	"AnimationId",
	"Image",
	"Text",
	"Source",
}

-- Positions and sizes rounded to 0.01, so float drift on save is not a change.
local function format(value)
	local kind = typeof(value)
	local function round(number)
		return string.format("%.2f", number)
	end
	if kind == "Vector3" then
		return round(value.X) .. "," .. round(value.Y) .. "," .. round(value.Z)
	elseif kind == "CFrame" then
		local parts = { value:GetComponents() }
		for i, number in parts do
			parts[i] = round(number)
		end
		return table.concat(parts, ",")
	elseif kind == "number" then
		return string.format("%.4f", value)
	end
	return tostring(value)
end

local function fingerprint(root)
	local entries = {}
	-- Positions relative to the package's pivot: moving the whole package is not a change.
	local okPivot, origin = pcall(function()
		return root:GetPivot()
	end)
	origin = if okPivot then origin else CFrame.identity
	local function visit(instance, path)
		-- PackageLink is local only; TouchInterest is made by the engine on demand.
		if instance:IsA("PackageLink") or instance.ClassName == "TouchTransmitter" then
			return
		end
		local parts = { instance.ClassName }
		for _, name in PROPS do
			local ok, value = pcall(function()
				return instance[name]
			end)
			if ok and value ~= nil then
				if typeof(value) == "CFrame" then
					value = origin:ToObjectSpace(value)
				end
				table.insert(parts, name .. "=" .. format(value))
			end
		end
		local attributes = {}
		for name, value in instance:GetAttributes() do
			table.insert(attributes, name .. "=" .. tostring(value))
		end
		table.sort(attributes)
		table.insert(parts, table.concat(attributes, ","))
		entries[path] = fnv(table.concat(parts, "|"))
		local seen = {}
		for _, child in instance:GetChildren() do
			local key = child.Name
			seen[key] = (seen[key] or 0) + 1
			if seen[key] > 1 then
				key ..= "#" .. seen[key]
			end
			visit(child, path .. "/" .. key)
		end
	end
	visit(root, "")
	return entries
end

local results = {}
local total = 0
for _, link in game:GetDescendants() do
	if link:IsA("PackageLink") then
		total += 1
	end
	if link:IsA("PackageLink") and #results < payload.limit then
		local root = link.Parent
		local item = { path = root:GetFullName(), version = link.VersionNumber }
		local ok, objects = pcall(function()
			return game:GetObjects(link.PackageId)
		end)
		if not ok or not objects[1] then
			item.error = "Could not load the published version: " .. tostring(objects)
		else
			local published = objects[1]
			local mine, theirs = fingerprint(root), fingerprint(published)
			published:Destroy()
			local added, removed, changed = {}, {}, {}
			for path, hash in mine do
				if theirs[path] == nil then
					table.insert(added, path)
				elseif theirs[path] ~= hash then
					table.insert(changed, path)
				end
			end
			for path in theirs do
				if mine[path] == nil then
					table.insert(removed, path)
				end
			end
			table.sort(added)
			table.sort(removed)
			table.sort(changed)
			item.differs = #added + #removed + #changed > 0
			item.added, item.removed, item.changed = #added, #removed, #changed
			item.examples = {}
			for _, list in { { "added", added }, { "removed", removed }, { "changed", changed } } do
				for i = 1, math.min(5, #list[2]) do
					table.insert(item.examples, list[1] .. " " .. list[2][i])
				end
			end
		end
		table.insert(results, item)
		task.wait()
	end
end
return HttpService:JSONEncode({ packages = results, total = total })
