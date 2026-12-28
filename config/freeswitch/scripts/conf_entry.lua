-- PIN-protected conference entry.
-- dialplan/default/00_pin_conference.xml sets conf_room and conf_pin for every dialed number that
-- has a PIN in the mod_db realm kaman_conf_pins (Set-FsConference -Pin).
--
-- Moderators join without a PIN. Everyone else must enter the PIN and, when the room has a
-- designated moderator that has not arrived yet, waits on hold (wait-mod) until one joins.
-- A room's moderators are the extensions listed in kaman_conf_moderators/<room>
-- (Set-FsConference -Moderators); an extension equal to the room number also moderates it.

local api = freeswitch.API()
local sounds = freeswitch.getGlobalVariable("sounds_dir") .. "/fa/conf/"
-- playAndGetDigits() takes the timeout in MILLISECONDS (the Lua binding passes it unchanged to
-- switch_play_and_get_digits). With the former value 8 the caller had 8 ms after the prompt to
-- type: every first attempt failed, the "invalid PIN" prompt played and only digits that happened
-- to be typed during that prompt were picked up by the next attempt.
local pin_tries, pin_timeout = 3, 8000

local room = session:getVariable("conf_room")
local pin = session:getVariable("conf_pin")
local caller = session:getVariable("caller_id_number")
-- The extension that logged in. The caller ID comes from the From header, which every phone can set to
-- the number of a moderator, so it must not decide who gets in without a PIN.
local login = session:getVariable("user_name")
local domain = session:getVariable("domain_name")
local conference = room .. "-" .. domain

local function log(text)
	freeswitch.consoleLog("INFO", "conference " .. room .. ": " .. caller .. " " .. text .. "\n")
end

local function db_select(realm, key)
	local value = api:executeString("db select/" .. realm .. "/" .. key)
	if value:sub(1, 1) == "-" or value:sub(1, 1) == "!" then
		return ""
	end
	return value
end

local function live_moderator()
	for line in string.gmatch(api:executeString("conference " .. conference .. " list"), "[^\r\n]+") do
		local flags = line:match("^[^;]*;[^;]*;[^;]*;[^;]*;[^;]*;([^;]*);")
		if flags and ("|" .. flags .. "|"):find("|moderator|", 1, true) then
			return true
		end
	end
	return false
end

local moderators = db_select("kaman_conf_moderators", room)

local function is_moderator()
	if not login then
		return false
	end
	if login == room then
		return true
	end
	for number in string.gmatch(moderators, "[^,%s]+") do
		if number == login then
			return true
		end
	end
	return false
end

session:answer()

if is_moderator() then
	if api:executeString("conference " .. conference .. " count"):sub(1, 1) == "-" then
		session:streamFile(sounds .. "conf_created.wav")
	end
	log("joined as moderator")
	session:execute("conference", conference .. "@default+flags{moderator}")
	return
end

-- NOTE: the Lua binding's positional order is (min, max, tries, timeout, terminators,
-- prompt, invalid_prompt, digits_regex, var_name, ...) - the regex comes BEFORE the
-- variable name. The regex itself must be a PCRE expression, not a Lua pattern
-- (so "^[0-9]+$", not "^%d+$").
session:playAndGetDigits(3, 10, pin_tries, pin_timeout, "#", sounds .. "welcome_enter_pin.wav",
	sounds .. "invalid_pin.wav", "^[0-9]+$", "entered_pin")

if session:getVariable("entered_pin") ~= pin then
	session:streamFile(sounds .. "invalid_pin.wav")
	log("rejected: wrong PIN")
	session:hangup("CALL_REJECTED")
	return
end

local waits = (moderators ~= "" or api:executeString("user_exists id " .. room .. " " .. domain) == "true")
	and not live_moderator()

if waits then
	session:streamFile(sounds .. "wait_for_moderator.wav")
	log("joined as member, waiting for a moderator")
	session:execute("conference", conference .. "@default+flags{wait-mod}")
else
	log("joined as member")
	session:execute("conference", conference .. "@default")
end
