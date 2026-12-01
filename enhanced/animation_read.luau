-- Reads a KeyframeSequence and poses a rig at a time, in Edit mode, for
-- extra_animation_read. Prefixed by test_tools.py with `local payload = ...`.
--   payload.mode == "read": summary of the animation (keyframes, markers, joints).
--   payload.mode == "pose": play it on payload.rig at payload.time and return framing.
--   payload.mode == "restore": undo a pose.
local HttpService = game:GetService("HttpService")
local KeyframeSequenceProvider = game:GetService("KeyframeSequenceProvider")
shared.__FoundryAnimation = shared.__FoundryAnimation or {}
local store = shared.__FoundryAnimation

local function find(path)
	local current = game
	for _, name in path do
		local found
		for _, child in current:GetChildren() do
			if child.Name == name then
				assert(not found, "Ambiguous path segment: " .. name)
				found = child
			end
		end
		current = assert(found, "Missing path segment: " .. name)
	end
	return current
end

local function restore(token)
	local state = store[token]
	if not state then
		return { restored = false }
	end
	store[token] = nil
	-- Each step on its own: one failure (rig deleted meanwhile) must not skip the rest.
	pcall(function()
		state.track:Stop(0)
		state.animator:StepAnimations(0)
	end)
	for joint, transform in state.transforms do
		pcall(function()
			joint.Transform = transform
		end)
	end
	if state.animation then
		pcall(state.animation.Destroy, state.animation)
	end
	if state.created then
		pcall(state.animator.Destroy, state.animator)
	end
	return { restored = true }
end

if payload.mode == "restore" then
	return HttpService:JSONEncode(restore(payload.token))
end

-- The animation: a KeyframeSequence, an Animation, or an asset id.
local sequence
if payload.path then
	local target = find(payload.path)
	if target:IsA("KeyframeSequence") then
		sequence = target
	elseif target:IsA("Animation") then
		sequence = KeyframeSequenceProvider:GetKeyframeSequenceAsync(target.AnimationId)
	else
		error("Expected a KeyframeSequence or Animation, got " .. target.ClassName)
	end
else
	local id = tostring(payload.asset_id)
	if not string.find(id, "://") then
		id = "rbxassetid://" .. id
	end
	sequence = KeyframeSequenceProvider:GetKeyframeSequenceAsync(id)
end

if payload.mode == "read" then
	local wanted = {}
	for _, name in payload.joints or {} do
		wanted[name] = true
	end
	local joints, order = {}, {}
	local keyframes = {}
	local frames = sequence:GetKeyframes()
	table.sort(frames, function(a, b)
		return a.Time < b.Time
	end)
	for _, keyframe in frames do
		local poses, detail = 0, {}
		local function visit(pose)
			if pose:IsA("Pose") then
				poses += 1
				if not joints[pose.Name] then
					joints[pose.Name] = true
					table.insert(order, pose.Name)
				end
				if wanted[pose.Name] then
					local position = pose.CFrame.Position
					local rx, ry, rz = pose.CFrame:ToOrientation()
					local function round(value)
						return math.round(value * 1000) / 1000
					end
					detail[pose.Name] = {
						x = round(position.X),
						y = round(position.Y),
						z = round(position.Z),
						rx = round(math.deg(rx)),
						ry = round(math.deg(ry)),
						rz = round(math.deg(rz)),
						weight = pose.Weight,
						easing = pose.EasingStyle.Name,
					}
				end
			end
			for _, child in pose:GetChildren() do
				visit(child)
			end
		end
		for _, child in keyframe:GetChildren() do
			visit(child)
		end
		local markers = {}
		for _, marker in keyframe:GetMarkers() do
			table.insert(markers, { name = marker.Name, value = marker.Value })
		end
		table.insert(keyframes, {
			time = keyframe.Time,
			name = keyframe.Name,
			poses = poses,
			markers = if #markers > 0 then markers else nil,
			joints = if next(detail) then detail else nil,
		})
	end
	-- Baked animations have a keyframe every frame: keep the named ones, the ones
	-- with markers, the first and last, and up to 30 evenly spaced curve samples.
	local notable, curve = {}, {}
	local step = math.max(1, #keyframes / 30)
	local nextSample = 1
	for index, keyframe in keyframes do
		local named = keyframe.name ~= "Keyframe" and keyframe.name ~= ""
		if named or keyframe.markers or index == 1 or index == #keyframes then
			table.insert(notable, { time = keyframe.time, name = keyframe.name, markers = keyframe.markers })
		end
		if keyframe.joints and index >= nextSample then
			table.insert(curve, { time = keyframe.time, joints = keyframe.joints })
			nextSample += step
		end
	end
	local spacing = if #keyframes > 1 then (keyframes[#keyframes].time - keyframes[1].time) / (#keyframes - 1) else 0
	return HttpService:JSONEncode({
		name = sequence.Name,
		loop = sequence.Loop,
		priority = sequence.Priority.Name,
		length = if #frames > 0 then frames[#frames].Time else 0,
		keyframe_count = #frames,
		average_spacing = spacing,
		baked = #frames > 40 and spacing < 0.05,
		keyframes = table.move(notable, 1, math.min(#notable, 150), 1, {}),
		joint_curves = if #curve > 0 then curve else nil,
		joints = order,
	})
end

assert(payload.mode == "pose", "Unknown mode")
local rig = find(payload.rig)
local controller = rig:FindFirstChildWhichIsA("Humanoid") or rig:FindFirstChildWhichIsA("AnimationController")
assert(controller, "The rig needs a Humanoid or AnimationController")
-- Save every joint's current Transform first (the Animation Editor may have posed it),
-- and register the state before anything can fail, so restore always has what it needs.
local transforms = {}
for _, joint in rig:GetDescendants() do
	if joint:IsA("Motor6D") then
		transforms[joint] = joint.Transform
	end
end
local state = { rig = rig, transforms = transforms, created = false }
store[payload.token] = state
local ok, problem = pcall(function()
	local animator = controller:FindFirstChildWhichIsA("Animator")
	if not animator then
		animator = Instance.new("Animator")
		animator.Parent = controller
		state.created = true
	end
	state.animator = animator
	state.animation = Instance.new("Animation")
	state.animation.AnimationId = KeyframeSequenceProvider:RegisterKeyframeSequence(sequence)
	state.track = animator:LoadAnimation(state.animation)
	state.track:Play(0, 1, 0)
	state.track.TimePosition = payload.time
	animator:StepAnimations(0)
end)
if not ok then
	restore(payload.token)
	error("Could not pose the rig (it was restored): " .. tostring(problem))
end
local track = state.track

local framed, pivot, size = pcall(rig.GetBoundingBox, rig)
if not framed then
	restore(payload.token)
	error("The rig has no parts to frame (it was restored): " .. tostring(pivot))
end
local look = pivot.LookVector
return HttpService:JSONEncode({
	token = payload.token,
	length = track.Length,
	time = track.TimePosition,
	center = { pivot.Position.X, pivot.Position.Y, pivot.Position.Z },
	look = { look.X, look.Y, look.Z },
	size = math.max(size.X, size.Y, size.Z),
})
