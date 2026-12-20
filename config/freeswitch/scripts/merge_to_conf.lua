-- Ad-hoc 3-way conference merge (KPBX-38 / KPBX-39).
-- sequential hunting (dialplan/default/01_sequential.xml) arms
--   execute_on_answer = lua merge_to_conf.lua hook <caller-leg uuid>
-- on every leg it originates. When that leg is answered:
--   hook   runs on the answered leg, starts `merge` in its own thread and returns at once
--   merge  waits until the caller and the answered leg are bridged. If the caller is already in
--          another call from the SAME DEVICE and that call is ON HOLD, both calls are merged
--          into the conference conf_<caller>@default:
--            the other party of the held call             -> conference
--            the caller's held line (same phone)           -> hung up
--            the caller's new line and the answered party  -> conference
--
-- Two conditions keep unrelated calls apart:
--   same device   - identical SIP Contact (host:port) of the two caller legs. The extension number
--                   alone is not enough: an extension may be registered on several phones at once
--                   (multiple-registrations=contact, used for sequential hunting).
--   on hold       - the other call must be on hold: the phone sent a re-INVITE with a=sendonly,
--                   FreeSWITCH then shows the caller's leg with callstate HELD (and records
--                   remote_audio_media_flow=sendonly on it); both are back to ACTIVE / sendrecv
--                   when the call is resumed. A phone that adds a third person always holds the
--                   first call. Without this check every endpoint with several concurrent calls
--                   (console, call-centre softphone, load generator, trunk) had its calls merged
--                   and the first of them hung up.

local api = freeswitch.API()
local script = freeswitch.getGlobalVariable("conf_dir") .. "/scripts/merge_to_conf.lua"
local conf_context, bridge_timeout = "default", 15

local function log(text)
	freeswitch.consoleLog("INFO", "merge_to_conf: " .. text .. "\n")
end

local function var(uuid, name)
	local value = api:executeString("uuid_getvar " .. uuid .. " " .. name)
	if value:sub(1, 1) == "-" or value:sub(1, 1) == "!" then
		return ""
	end
	return value
end

local function alive(uuid)
	return api:executeString("uuid_exists " .. uuid) == "true"
end

local function channels()
	local rows = {}
	for block in string.gmatch(api:executeString("show channels as xml"), "<row[^>]*>(.-)</row>") do
		local row = {}
		for key, value in string.gmatch(block, "<([%w_]+)>([^<]*)</[%w_]+>") do
			row[key] = value:gsub("&amp;", "&"):gsub("&lt;", "<"):gsub("&gt;", ">"):gsub("&quot;", '"')
		end
		rows[#rows + 1] = row
	end
	return rows
end

-- SIP Contact host:port of a channel's end point ("", when the channel is not a SIP leg)
local function device(uuid)
	local host, port = var(uuid, "sip_contact_host"), var(uuid, "sip_contact_port")
	if host == "" then
		return ""
	end
	return host .. ":" .. port
end

local function on_hold(channel)
	if channel.callstate == "HELD" then
		return true
	end
	-- other builds keep callstate ACTIVE: look at the media direction the phone asked for
	local remote = var(channel.uuid, "remote_audio_media_flow")
	return remote == "sendonly" or remote == "inactive"
end

-- the leg of the caller's device in its other call that is on hold, and the party it is bridged to
local function held_call(caller, caller_device, exclude)
	for _, channel in ipairs(channels()) do
		local mine = (channel.direction == "inbound" and channel.cid_num == caller)
			or (channel.direction == "outbound" and channel.dest == caller)
		if mine and not exclude[channel.uuid] and caller_device ~= ""
			and device(channel.uuid) == caller_device and on_hold(channel) then
			return channel.uuid, var(channel.uuid, "signal_bond")
		end
	end
end

local function merge(caller_leg, answered_leg)
	local waited = 0
	while var(caller_leg, "signal_bond") ~= answered_leg and waited < bridge_timeout * 1000 do
		if not (alive(caller_leg) and alive(answered_leg)) then
			return
		end
		freeswitch.msleep(250)
		waited = waited + 250
	end
	if var(caller_leg, "signal_bond") ~= answered_leg then
		return
	end

	local caller = var(caller_leg, "caller_id_number")
	local held_leg, other_party = held_call(caller, device(caller_leg),
		{ [caller_leg] = true, [answered_leg] = true })
	if not other_party or other_party == "" or not alive(other_party) then
		return
	end

	local target = "conf_" .. caller .. " XML " .. conf_context
	api:executeString("uuid_varset " .. answered_leg .. " caller_id_number " .. var(answered_leg, "destination_number"))
	api:executeString("uuid_transfer " .. other_party .. " " .. target)
	if alive(held_leg) then
		api:executeString("uuid_kill " .. held_leg)
	end
	api:executeString("uuid_transfer " .. caller_leg .. " " .. target)
	api:executeString("uuid_transfer " .. answered_leg .. " " .. target)
	log("merged calls of " .. caller .. " into conf_" .. caller)
end

if argv[1] == "hook" then
	api:executeString("luarun " .. script .. " merge " .. argv[2] .. " " .. session:getVariable("uuid"))
elseif argv[1] == "merge" then
	merge(argv[2], argv[3])
end
