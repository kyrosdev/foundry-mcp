-- Runs payload.source as a temporary Script (server) or LocalScript (client)
-- inside the running game, so it shares the game's module cache. Prefixed by
-- game_tools.py with `local payload = ...`.
local HttpService = game:GetService("HttpService")
local LogService = game:GetService("LogService")
local RunService = game:GetService("RunService")

assert(RunService:IsRunning(), "The game is not running. Start Play first.")

local isClient = RunService:IsClient()
local host = Instance.new(if isClient then "LocalScript" else "Script")
host.Name = "FoundryGameLuau_" .. payload.token
host.Archivable = false
host.Source = payload.source

local output = Instance.new("StringValue")
output.Name = "FoundryResult"
output.Parent = host

local compileError
local connection = LogService.MessageOut:Connect(function(message, kind)
	-- After the first line runs, errors naming the script come from the snippet's
	-- own threads; they stay in the Output and do not end the run.
	if
		kind == Enum.MessageType.MessageError
		and not host:GetAttribute("FoundryStarted")
		and string.find(message, host.Name, 1, true)
	then
		compileError = compileError or message
	end
end)

local parent
if isClient then
	local player = game:GetService("Players").LocalPlayer
	parent = player:FindFirstChildOfClass("PlayerScripts") or player:WaitForChild("PlayerGui", 5)
	assert(parent, "No PlayerScripts or PlayerGui for the local player")
else
	parent = game:GetService("ServerScriptService")
end
host.Parent = parent

local deadline = os.clock() + payload.timeout
while output.Value == "" and not compileError and os.clock() < deadline do
	task.wait(0.03)
end
connection:Disconnect()
local raw = output.Value
-- Destroying the host also stops any thread the snippet left running.
host:Destroy()

if raw ~= "" then
	return raw
end
if compileError then
	return HttpService:JSONEncode({ ok = false, stage = "compile", error = compileError })
end
return HttpService:JSONEncode({
	ok = false,
	stage = "timeout",
	error = "No result after " .. payload.timeout .. " s. The snippet was stopped.",
})
