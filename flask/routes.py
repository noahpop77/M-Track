from flask import Flask, render_template, request, jsonify, send_from_directory, redirect
from urllib.parse import unquote
import json
import os
import sys
import time
import math
import threading
import logging
from collections import deque
from configparser import ConfigParser
from os.path import abspath, dirname

sys.path.append(dirname(dirname(abspath(__file__))))
from mTrack.update import *
from mTrack.fetch import *


# Config file initiators for use in getting API key from config.ini
file = "../config.ini"
config = ConfigParser()
config.read(file)
# Prefer the environment variable so the key does not have to live in a file.
RIOTAPIKEY = os.environ.get("RIOT_API_KEY") or config.get('KEYS', 'riotapi', fallback='')

# init app
app = Flask(__name__)

STATIC_DIR = os.path.join(dirname(abspath(__file__)), 'static')

# Bump the query string on CSS/JS links whenever one of those files changes so
# browsers pick up the new version even though /static/ is cached for a day.
def staticAssetVersion():
    latest = 0
    for root, _, filenames in os.walk(STATIC_DIR):
        for filename in filenames:
            if not filename.endswith(('.css', '.js')):
                continue
            try:
                latest = max(latest, os.path.getmtime(os.path.join(root, filename)))
            except OSError:
                pass
    return str(int(latest))

@app.context_processor
def injectStaticAssetVersion():
    return {'static_version': staticAssetVersion()}

ALLOWED_REGIONS = {"na1", "euw1", "eun1"}
REGION_SLUGS = {"na": "na1", "euw": "euw1", "eune": "eun1"}

LIVE_GAME_CACHE_TTL = 20
_LIVE_GAME_CACHE = {}

QUEUE_LABELS = {
    400: "Normal Draft",
    420: "Ranked Solo/Duo",
    430: "Normal Blind",
    440: "Ranked Flex",
    450: "ARAM",
    490: "Quickplay",
    700: "Clash",
    1700: "Arena",
}

# ==================================================================
# Level 1 in-memory rate limiting & Riot API quota protection
# (single-process, thread-safe; no Redis/external service required)
# ==================================================================

def _envInt(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


RL_HEAVY_PER_MIN = _envInt("MTRACK_RL_HEAVY_PER_MIN", 30)
RL_LIGHT_PER_MIN = _envInt("MTRACK_RL_LIGHT_PER_MIN", 90)
REFRESH_COOLDOWN_SEC = _envInt("MTRACK_REFRESH_COOLDOWN_SEC", 20)
LIVE_FORCE_COOLDOWN_SEC = 10
GLOBAL_RIOT_BUDGET_2M = _envInt("MTRACK_GLOBAL_RIOT_BUDGET_2M", 180)
ENRICH_RIOT_BUDGET_2M = _envInt("MTRACK_ENRICH_RIOT_BUDGET_2M", 80)


class SlidingWindowLimiter:
    """Thread-safe per-key sliding-window request/cost limiter."""

    def __init__(self, maxUnits, windowSec):
        self.maxUnits = maxUnits
        self.windowSec = windowSec
        self._lock = threading.Lock()
        self._buckets = {}
        self._lastPrune = time.monotonic()

    def _prune(self, now):
        cutoff = now - self.windowSec
        staleKeys = [k for k, q in self._buckets.items() if not q or q[-1][0] <= cutoff]
        for k in staleKeys:
            del self._buckets[k]
        self._lastPrune = now

    def checkAndConsume(self, key, cost=1):
        now = time.monotonic()
        cutoff = now - self.windowSec
        with self._lock:
            if (now - self._lastPrune) > self.windowSec * 2:
                self._prune(now)

            q = self._buckets.get(key)
            if q is None:
                q = deque()
                self._buckets[key] = q

            while q and q[0][0] <= cutoff:
                q.popleft()

            used = sum(amount for _, amount in q)
            if used + cost > self.maxUnits:
                retryAfter = max(1, math.ceil((q[0][0] + self.windowSec) - now)) if q else self.windowSec
                return False, retryAfter

            q.append((now, cost))
            return True, 0


class CooldownTracker:
    """Thread-safe per-key cooldown gate (e.g., per-player Refresh cooldown)."""

    def __init__(self, cooldownSec):
        self.cooldownSec = cooldownSec
        self._lock = threading.Lock()
        self._lastSeen = {}

    def check(self, key):
        now = time.monotonic()
        with self._lock:
            prev = self._lastSeen.get(key)
            if prev is not None and (now - prev) < self.cooldownSec:
                return False, max(1, math.ceil(self.cooldownSec - (now - prev)))
            return True, 0

    def mark(self, key):
        now = time.monotonic()
        with self._lock:
            if len(self._lastSeen) > 5000:
                cutoff = now - self.cooldownSec
                self._lastSeen = {k: ts for k, ts in self._lastSeen.items() if ts > cutoff}
            self._lastSeen[key] = now


_heavyLimiter = SlidingWindowLimiter(RL_HEAVY_PER_MIN, 60)
_lightLimiter = SlidingWindowLimiter(RL_LIGHT_PER_MIN, 60)
_globalBudget = SlidingWindowLimiter(GLOBAL_RIOT_BUDGET_2M, 120)
_enrichBudget = SlidingWindowLimiter(ENRICH_RIOT_BUDGET_2M, 120)
_refreshCooldown = CooldownTracker(REFRESH_COOLDOWN_SEC)
_liveForceCooldown = CooldownTracker(LIVE_FORCE_COOLDOWN_SEC)


def getClientIp():
    # Trust X-Forwarded-For only when explicitly behind a configured reverse proxy.
    if os.environ.get("MTRACK_TRUST_PROXY") == "1":
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def rateLimitResponse(message, retryAfter):
    resp = jsonify({"error": message, "retryAfter": retryAfter})
    resp.status_code = 429
    resp.headers["Retry-After"] = str(retryAfter)
    return resp


def enforceIpLimit(bucketName, heavy=False):
    limiter = _heavyLimiter if heavy else _lightLimiter
    allowed, retryAfter = limiter.checkAndConsume((bucketName, getClientIp()), 1)
    if not allowed:
        return rateLimitResponse(
            f"Too many requests. Please wait {retryAfter}s and try again.",
            retryAfter,
        )
    return None


def consumeGlobalBudget(cost=1):
    return _globalBudget.checkAndConsume("global", cost)


def consumeEnrichBudget(cost=1):
    return _enrichBudget.checkAndConsume("enrich", cost)

# Shared request validation so a malformed body returns 400 instead of a 500.
def getRequestJSON(requiredKeys):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return None, (jsonify({"error": "Request body must be JSON."}), 400)

    for key in requiredKeys:
        if key not in payload:
            return None, (jsonify({"error": f"Missing field: {key}"}), 400)

        value = payload[key]
        if key == "excludeGameIDs":
            if not isinstance(value, list):
                return None, (jsonify({"error": "excludeGameIDs must be a list."}), 400)
        elif not isinstance(value, str):
            return None, (jsonify({"error": f"{key} must be a string."}), 400)

    if "regionSelect" in payload and payload["regionSelect"] not in ALLOWED_REGIONS:
        return None, (jsonify({"error": "Unsupported region."}), 400)

    return payload, None

def testEndpointsEnabled():
    return os.environ.get("MTRACK_ENABLE_TEST_ENDPOINTS") == "1"


def safeInt(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def clientRankFromRow(rankRow):
    """Trim a stored rank row down to the fields the scoreboard needs."""
    if not isinstance(rankRow, dict):
        return None

    tier = str(rankRow.get("tier") or "").upper()
    if not tier:
        return None
    if tier == "UNRANKED":
        return {"tier": "UNRANKED"}

    result = {
        "tier": tier,
        "rank": str(rankRow.get("rank") or "").upper(),
        "leaguePoints": safeInt(rankRow.get("leaguePoints")),
        "wins": safeInt(rankRow.get("wins")),
        "losses": safeInt(rankRow.get("losses")),
    }
    if "hotStreak" in rankRow:
        result["hotStreak"] = bool(rankRow.get("hotStreak"))
    else:
        flags = getCachedRankFlags(rankRow.get("encryptedPUUID"))
        if "hotStreak" in flags:
            result["hotStreak"] = flags["hotStreak"]
    return result


def enrichGameData(gameData):
    """Attach PUUIDs (for older stored matches) and cached ranks in one pass."""
    if not isinstance(gameData, list):
        return gameData

    puuids = []
    for game in gameData:
        if not isinstance(game, dict):
            continue

        participants = game.get("participants")
        if isinstance(participants, str):
            try:
                participants = json.loads(participants)
            except ValueError:
                participants = []
        if not isinstance(participants, list):
            participants = []

        matchData = game.get("matchData")
        if not isinstance(matchData, list):
            continue

        for index, participant in enumerate(matchData):
            if not isinstance(participant, dict):
                continue
            puuid = participant.get("puuid")
            if not puuid and index < len(participants):
                entry = participants[index]
                if isinstance(entry, dict):
                    entry = entry.get("puuid")
                if isinstance(entry, str):
                    puuid = entry
            if puuid:
                participant["puuid"] = puuid
                puuids.append(puuid)

    ranks = fetchRanksByPuuids(list(set(puuids))) if puuids else {}

    for game in gameData:
        if not isinstance(game, dict) or not isinstance(game.get("matchData"), list):
            continue
        for participant in game["matchData"]:
            if not isinstance(participant, dict):
                continue
            participant["rank"] = clientRankFromRow(ranks.get(participant.get("puuid")))

    return gameData

# Static files are fingerprinted by content in practice (sprites/CSS change
# rarely); let browsers cache them for a day while still honouring ETags.
@app.after_request
def addStaticCacheHeaders(response):
    if request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=86400'
    elif response.mimetype == 'text/html':
        # Always revalidate pages so they pick up the current asset versions.
        response.headers['Cache-Control'] = 'no-cache'
    return response

# Initializes logger for fask routes

# Sets the log level of the default flask logger to ERROR so the log file doesnt get spammed
errorlog = logging.getLogger('werkzeug')
errorlog.setLevel(logging.ERROR)

# Ensure the directory exists
logDirectory = "../Logs"
logFile = "routes.log"
logPath = os.path.join(logDirectory, logFile)

# Check if the directory exists, if not, create it
if not os.path.exists(logDirectory):
    os.makedirs(logDirectory)

# Check if the file exists, if not, create it
if not os.path.exists(logPath):
    open(logPath, 'w').close()

# Set up logging
logging.basicConfig(level=logging.INFO, filename=logPath, encoding='utf-8')







@app.route('/', methods=['GET'])
def homePage():
    return render_template(
        'mtrack.html',
        initial_riot_id='',
        initial_region='',
        page_title='M-Track — Match History',
    )


@app.route('/summoners/<region>/<path:slug>', methods=['GET'])
def summonerPage(region, slug):
    regionKey = str(region or '').strip().lower()
    regionCode = REGION_SLUGS.get(regionKey)
    if not regionCode:
        return redirect('/')

    decoded = unquote(str(slug or '')).strip()
    if '-' not in decoded:
        return redirect('/')

    gameName, tagLine = decoded.rsplit('-', 1)
    gameName = gameName.strip()
    tagLine = tagLine.strip()
    if not gameName or not tagLine:
        return redirect('/')

    riotID = f"{gameName}#{tagLine}"
    return render_template(
        'mtrack.html',
        initial_riot_id=riotID,
        initial_region=regionCode,
        page_title=f"{riotID} — M-Track",
    )


@app.route('/classic', methods=['GET'])
def classicPage():
    return render_template('mtrack-classic.html')




# Main search function associated with the websites searchbar.
@app.route('/showMore', methods=['POST'])
def showMore():
    limitError = enforceIpLimit("showMore", heavy=True)
    if limitError:
        return limitError

    # Takes input name from request body
    # Splits riotID and loads it into variables for use later
    payload, error = getRequestJSON(["searchedUser", "excludeGameIDs", "regionSelect"])
    if error:
        return error

    regionSelect = payload["regionSelect"]
    riotGameName, riotTagLine = riotSplitID(payload["searchedUser"])
    if not riotTagLine:
        return jsonify({"error": "Riot ID must include a #tagline."}), 400
    riotID = f"{riotGameName}#{riotTagLine}"


    gameIDs = payload["excludeGameIDs"]

    # Resolve the PUUID explicitly: fetchFromRiotIDDB returns None for an
    # unknown Riot ID, it does not raise TypeError.
    riotIDPuuid = fetchFromRiotIDDB(riotID)
    if not riotIDPuuid:
        allowed, retryAfter = consumeGlobalBudget(1)
        if not allowed:
            return rateLimitResponse(
                f"Riot API budget temporarily busy — try again in {retryAfter}s.",
                retryAfter,
            )
        riotIDPuuid = queryRiotIDInfo(riotGameName, riotTagLine, regionSelect, RIOTAPIKEY)
        if not riotIDPuuid:
            return jsonify({"error": "Summoner not found."}), 404
        insertDatabaseRiotID(riotID, riotIDPuuid)

    startPosition = len(gameIDs)

    # Gets gamedata from the DB associated with the summonerName to look for pre-existing data
    gameData = fetchFromMatchHistoryDB(riotID, 20, startPosition)
    # If there is no pre-existing data it will run mtrack(get new data) and then pull it from the database
    
    
    if len(gameData) < 1:
        allowed, retryAfter = consumeGlobalBudget(5)
        if not allowed:
            return rateLimitResponse(
                f"Riot API budget temporarily busy — try again in {retryAfter}s.",
                retryAfter,
            )
        mtrack(riotID, riotIDPuuid, regionSelect, RIOTAPIKEY, 20, startPosition)
        gameData = fetchFromMatchHistoryDB(riotID, 20, startPosition)

    matchData = []
    for i in gameData:
        matchData.append(i['matchData'])
    
    # Player card data
    playerStats = []
    # Loops through match data, gets player card data and 
    for i in matchData:
        try:
            for player in i:
                
                if player['riotID'].lower() == riotID.lower():
                    playerStats.append(player)
                    break
        except IndexError:
            break
        except Exception as e:
            print(e)
    
    enrichGameData(gameData)

    return jsonify({ 
        'gameData': gameData,
        'playerStats': playerStats,
        'matchData': matchData,
        'riotID': riotID
    })










# Main search function associated with the websites searchbar.
@app.route('/summonerSearch', methods=['POST'])
def summonerSearch():
    limitError = enforceIpLimit("summonerSearch", heavy=True)
    if limitError:
        return limitError

    #logging.info(f"Connection incoming from - {request.remote_addr} to /matchHistory")

    # Takes input name from request body
    # Splits riotID and loads it into variables for use later
    payload, error = getRequestJSON(["summonerName", "regionSelect"])
    if error:
        return error

    regionSelect = payload["regionSelect"]
    riotGameName, riotTagLine = riotSplitID(payload["summonerName"])
    if not riotTagLine:
        return jsonify({"error": "Riot ID must include a #tagline."}), 400
    riotID = f"{riotGameName}#{riotTagLine}"
    
    riotIDPuuid = fetchFromRiotIDDB(riotID)
    if not riotIDPuuid:
        allowed, retryAfter = consumeGlobalBudget(1)
        if not allowed:
            return rateLimitResponse(
                f"Riot API budget temporarily busy — try again in {retryAfter}s.",
                retryAfter,
            )
        riotIDPuuid = queryRiotIDInfo(riotGameName, riotTagLine, regionSelect, RIOTAPIKEY)
        if not riotIDPuuid:
            return jsonify({"error": "Summoner not found."}), 404
        insertDatabaseRiotID(riotID, riotIDPuuid)
    
    #print(riotIDPuuid)
    # Gets gamedata from the DB associated with the summonerName to look for pre-existing data
    gameData = fetchFromMatchHistoryDB(riotID, 20)

    # If there is no pre-existing data it will run mtrack(get new data) and then pull it from the database
    if len(gameData) < 1:
        allowed, retryAfter = consumeGlobalBudget(5)
        if not allowed:
            return rateLimitResponse(
                f"Riot API budget temporarily busy — try again in {retryAfter}s.",
                retryAfter,
            )
        mtrack(riotID, riotIDPuuid, regionSelect, RIOTAPIKEY, 20)
        gameData = fetchFromMatchHistoryDB(riotID, 20)

    matchData = []
    
    
    for i in gameData:
        matchData.append(i['matchData'])
    
    # Player card data
    playerStats = []
    # Loops through match data, gets player card data and 
    for i in matchData:
        try:
            for player in i:
                if player['riotID'].lower() == riotID.lower():
                    playerStats.append(player)
                    break
        except IndexError:
            break
        except Exception as e:
            print(e)

    enrichGameData(gameData)

    return jsonify({ 
        'gameData': gameData,
        'playerStats': playerStats,
        'matchData': matchData,
        'riotID': riotID
    })





# /getHistory is different from summonerSearch in that it will ALWAYS get new info rather than displaying existing data and only getting new data if there is no gamedata on the searched user like summonerSearch

# Endpoint hit when the update button is hit on the match history page
@app.route('/getHistory', methods=['POST'])
def getHistory():
    limitError = enforceIpLimit("getHistory", heavy=True)
    if limitError:
        return limitError

    # Takes input name from request body
    # Splits riotID and loads it into variables for use later
    payload, error = getRequestJSON(["riotID", "regionSelect"])
    if error:
        return error

    riotID = payload["riotID"]
    regionSelect = payload["regionSelect"]

    riotGameName, riotTagLine = riotSplitID(riotID)
    if not riotTagLine:
        return jsonify({"error": "Riot ID must include a #tagline."}), 400
    riotID = f"{riotGameName}#{riotTagLine}"

    riotIDPuuid = fetchFromRiotIDDB(riotID)
    if not riotIDPuuid:
        allowed, retryAfter = consumeGlobalBudget(1)
        if not allowed:
            return rateLimitResponse(
                f"Riot API budget temporarily busy — try again in {retryAfter}s.",
                retryAfter,
            )
        riotIDPuuid = queryRiotIDInfo(riotGameName, riotTagLine, regionSelect, RIOTAPIKEY)
        if not riotIDPuuid:
            return jsonify({"error": "Summoner not found."}), 404
        insertDatabaseRiotID(riotID, riotIDPuuid)

    cooldownKey = (regionSelect, riotIDPuuid)
    canRefresh, retryAfter = _refreshCooldown.check(cooldownKey)
    if not canRefresh:
        return rateLimitResponse(
            f"Recently updated — try refreshing again in {retryAfter}s.",
            retryAfter,
        )

    allowed, retryAfter = consumeGlobalBudget(6)
    if not allowed:
        return rateLimitResponse(
            f"Riot API budget temporarily busy — try again in {retryAfter}s.",
            retryAfter,
        )
    _refreshCooldown.mark(cooldownKey)

    # When the update button is pressed it will requery the ranked data associated with the account to update the database
    queryRankedInfo(riotIDPuuid, regionSelect, riotID, RIOTAPIKEY)
    
    mtrack(riotID, riotIDPuuid, regionSelect, RIOTAPIKEY, 20)
    gameData = fetchFromMatchHistoryDB(riotID, 20)

    matchData = []
    for i in gameData:
        matchData.append(i['matchData'])

    playerStats = []
    # Loops through match data, gets player card data and 
    for i in matchData:
        try:
            for player in i:
                # lower() is mandatory
                # If user inputs a username with incorrect cases it will
                # force it to match the case of the check condition
                if player['riotID'].lower() == riotID.lower():
                    playerStats.append(player)
                    break
        except IndexError:
            break
        except Exception as e:
            print(e)
            
    enrichGameData(gameData)

    return jsonify({ 
        'gameData': gameData,
        'playerStats': playerStats,
        'matchData': matchData,
        'riotID': riotID
    })





@app.route('/getRank', methods=['POST'])
def getRank():
    limitError = enforceIpLimit("getRank", heavy=False)
    if limitError:
        return limitError

    payload, error = getRequestJSON(["riotID", "regionSelect"])
    if error:
        return error

    riotID = payload["riotID"]
    regionSelect = payload["regionSelect"]

    riotGameName, riotTagLine = riotSplitID(riotID)
    if not riotTagLine:
        return jsonify({"error": "Riot ID must include a #tagline."}), 400
    riotID = f"{riotGameName}#{riotTagLine}"

    riotIDPuuid = fetchFromRiotIDDB(riotID)
    if not riotIDPuuid:
        allowed, retryAfter = consumeGlobalBudget(1)
        if not allowed:
            return rateLimitResponse(
                f"Riot API budget temporarily busy — try again in {retryAfter}s.",
                retryAfter,
            )
        riotIDPuuid = queryRiotIDInfo(riotGameName, riotTagLine, regionSelect, RIOTAPIKEY)
        if not riotIDPuuid:
            return jsonify({"error": "Summoner not found."}), 404
        insertDatabaseRiotID(riotID, riotIDPuuid)

    allowed, retryAfter = consumeGlobalBudget(1)
    if allowed:
        # Always refresh before returning when budget allows so the rank card stays current.
        queryRankedInfo(riotIDPuuid, regionSelect, riotID, RIOTAPIKEY)
    summonerRankDict = fetchFromSummonerRankedInfoDB(riotIDPuuid)

    if not summonerRankDict or rankIsUnranked(summonerRankDict):
        return jsonify({"error": "No Ranked Solo/Duo data for this player."}), 404

    return jsonify(summonerRankDict)



@app.route('/updateRank', methods=['POST'])
def updateRank():
    limitError = enforceIpLimit("updateRank", heavy=False)
    if limitError:
        return limitError

    payload, error = getRequestJSON(["riotID", "regionSelect"])
    if error:
        return error

    regionSelect = payload["regionSelect"]
    riotGameName, riotTagLine = riotSplitID(payload["riotID"])
    if not riotTagLine:
        return jsonify({"error": "Riot ID must include a #tagline."}), 400
    riotID = f"{riotGameName}#{riotTagLine}"

    riotIDPuuid = fetchFromRiotIDDB(riotID)
    if not riotIDPuuid:
        allowed, retryAfter = consumeGlobalBudget(1)
        if not allowed:
            return rateLimitResponse(
                f"Riot API budget temporarily busy — try again in {retryAfter}s.",
                retryAfter,
            )
        riotIDPuuid = queryRiotIDInfo(riotGameName, riotTagLine, regionSelect, RIOTAPIKEY)
        if not riotIDPuuid:
            return jsonify({"error": "Summoner not found."}), 404
        insertDatabaseRiotID(riotID, riotIDPuuid)

    allowed, retryAfter = consumeGlobalBudget(1)
    if allowed:
        queryRankedInfo(riotIDPuuid, regionSelect, riotID, RIOTAPIKEY)
    summonerRankDict = fetchFromSummonerRankedInfoDB(riotIDPuuid)
    
    if not summonerRankDict or rankIsUnranked(summonerRankDict):
        return jsonify({"error": "No Ranked Solo/Duo data for this player."}), 404
    
    return jsonify(summonerRankDict)


@app.route('/getLobbyRanks', methods=['POST'])
def getLobbyRanks():
    limitError = enforceIpLimit("getLobbyRanks", heavy=False)
    if limitError:
        return limitError

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be JSON."}), 400

    regionSelect = payload.get("regionSelect")
    if regionSelect not in ALLOWED_REGIONS:
        return jsonify({"error": "Unsupported region."}), 400

    players = payload.get("players")
    if not isinstance(players, list) or len(players) > 10:
        return jsonify({"error": "players must be a list of at most 10 players."}), 400

    fetchMissing = payload.get("fetchMissing") is True

    prepared = []
    puuids = []
    for player in players:
        if not isinstance(player, dict):
            return jsonify({"error": "Each player must be an object."}), 400

        riotID = player.get("riotID") if isinstance(player.get("riotID"), str) else ""
        puuid = player.get("puuid") if isinstance(player.get("puuid"), str) else ""
        if not puuid and riotID:
            puuid = fetchFromRiotIDDB(riotID) or ""
        if puuid:
            puuids.append(puuid)
        prepared.append({"riotID": riotID, "puuid": puuid})

    cached = fetchRanksByPuuids(list(set(puuids))) if puuids else {}
    ranks = {}
    missing = []

    for player in prepared:
        puuid = player["puuid"]
        if puuid and puuid in cached:
            ranks[puuid] = clientRankFromRow(cached[puuid])
        elif puuid or player["riotID"]:
            missing.append(player)

    rateLimited = False
    if fetchMissing:
        for player in missing:
            puuid = player["puuid"]
            riotID = player["riotID"]

            if not puuid:
                allowed, _ = consumeEnrichBudget(1)
                if not allowed:
                    rateLimited = True
                    break
                riotGameName, riotTagLine = riotSplitID(riotID)
                if not riotTagLine:
                    continue
                puuid = queryRiotIDInfo(riotGameName, riotTagLine, regionSelect, RIOTAPIKEY)
                if not puuid:
                    continue
                insertDatabaseRiotID(riotID, puuid)
                player["puuid"] = puuid

            allowed, _ = consumeEnrichBudget(1)
            if not allowed:
                rateLimited = True
                break
            result = queryRankedInfoByPuuid(puuid, regionSelect, riotID, RIOTAPIKEY)
            if isinstance(result, dict):
                if result.get("rateLimited"):
                    rateLimited = True
                    break
                ranks[puuid] = clientRankFromRow(result)
            elif result == "UNRANKED":
                ranks[puuid] = {"tier": "UNRANKED"}

    return jsonify({"ranks": ranks, "rateLimited": rateLimited})


@app.route('/getMatchRunes', methods=['POST'])
def getMatchRunes():
    limitError = enforceIpLimit("getMatchRunes", heavy=False)
    if limitError:
        return limitError

    payload, error = getRequestJSON(["gameID", "regionSelect"])
    if error:
        return error

    gameID = payload["gameID"].strip()
    if not gameID or len(gameID) > 32:
        return jsonify({"error": "Invalid game ID."}), 400

    allowed, retryAfter = consumeGlobalBudget(1)
    if not allowed:
        return rateLimitResponse(
            f"Riot API budget temporarily busy — try again in {retryAfter}s.",
            retryAfter,
        )

    match = fetchMatchById(gameID, payload["regionSelect"], RIOTAPIKEY)
    if not match:
        return jsonify({"error": "Could not load rune pages for this match."}), 404

    runeMap = loadRunePageMap()
    runePages = {}
    for participant in (match.get("info") or {}).get("participants") or []:
        if not isinstance(participant, dict):
            continue
        puuid = participant.get("puuid")
        page = buildRunePage(participant.get("perks"), runeMap)
        if puuid and page:
            runePages[puuid] = page

    bansByPuuid = extractParticipantBans(match)
    if not runePages and not bansByPuuid:
        return jsonify({"error": "No rune page data was found for this match."}), 404

    updateMatchRunePages(gameID, runePages, bansByPuuid)
    return jsonify({"runePages": runePages, "bans": bansByPuuid})


@app.route('/getLiveGame', methods=['POST'])
def getLiveGame():
    limitError = enforceIpLimit("getLiveGame", heavy=False)
    if limitError:
        return limitError

    payload, error = getRequestJSON(["riotID", "regionSelect"])
    if error:
        return error

    regionSelect = payload["regionSelect"]
    force = payload.get("force") is True
    riotGameName, riotTagLine = riotSplitID(payload["riotID"])
    if not riotTagLine:
        return jsonify({"error": "Riot ID must include a #tagline."}), 400
    riotID = f"{riotGameName}#{riotTagLine}"

    riotIDPuuid = fetchFromRiotIDDB(riotID)
    if not riotIDPuuid:
        allowed, retryAfter = consumeGlobalBudget(1)
        if not allowed:
            return rateLimitResponse(
                f"Riot API budget temporarily busy — try again in {retryAfter}s.",
                retryAfter,
            )
        riotIDPuuid = queryRiotIDInfo(riotGameName, riotTagLine, regionSelect, RIOTAPIKEY)
        if not riotIDPuuid:
            return jsonify({"error": "Summoner not found."}), 404
        insertDatabaseRiotID(riotID, riotIDPuuid)

    cacheKey = (regionSelect, riotIDPuuid)
    now = time.time()
    cachedEntry = _LIVE_GAME_CACHE.get(cacheKey)
    if cachedEntry:
        if not force and (now - cachedEntry["ts"]) < LIVE_GAME_CACHE_TTL:
            return jsonify(cachedEntry["data"])
        if force:
            canForce, _ = _liveForceCooldown.check(cacheKey)
            if not canForce:
                return jsonify(cachedEntry["data"])

    allowed, retryAfter = consumeGlobalBudget(1)
    if not allowed:
        if cachedEntry:
            return jsonify(cachedEntry["data"])
        return rateLimitResponse(
            f"Riot API budget temporarily busy — try again in {retryAfter}s.",
            retryAfter,
        )
    if force:
        _liveForceCooldown.mark(cacheKey)

    result = fetchActiveGameByPuuid(riotIDPuuid, regionSelect, RIOTAPIKEY)
    status = result.get("status")
    if status == "not_in_game":
        body = {"inGame": False}
        _LIVE_GAME_CACHE[cacheKey] = {"ts": now, "data": body}
        return jsonify(body)
    if status == "rate_limited":
        return jsonify({"error": "Riot rate limit reached. Try again shortly."}), 429
    if status != "ok":
        return jsonify({"error": "Could not load live game data."}), 502

    game = result["game"]
    champMap = loadChampIdMap()
    spellMap = loadSummonerSpellMap()
    runeMap = loadRunePageMap()

    rawParticipants = game.get("participants") or []
    puuids = [p.get("puuid") for p in rawParticipants if isinstance(p, dict) and p.get("puuid")]
    cachedRanks = fetchRanksByPuuids(list(set(puuids))) if puuids else {}

    participants = []
    for p in rawParticipants:
        if not isinstance(p, dict):
            continue
        puuid = p.get("puuid") or ""
        champId = str(p.get("championId") or "")
        champName = champMap.get(champId, "")
        spell1 = spellMap.get(str(p.get("spell1Id") or ""), "Not Found")
        spell2 = spellMap.get(str(p.get("spell2Id") or ""), "Not Found")
        runePage = buildRunePage(p.get("perks"), runeMap)
        primaryTree = (runePage or {}).get("primary") or {}
        secondaryTree = (runePage or {}).get("secondary") or {}
        primaryRunes = primaryTree.get("runes") or []
        keystoneName = primaryRunes[0].get("name", "") if primaryRunes else ""
        secondaryName = secondaryTree.get("name", "")

        displayName = p.get("riotId") or p.get("summonerName") or "Unknown"
        participants.append({
            "puuid": puuid,
            "riotID": displayName,
            "playerTeamID": p.get("teamId"),
            "championId": safeInt(p.get("championId")),
            "Champ": champName,
            "summonerSpell1": spell1,
            "summonerSpell2": spell2,
            "keystone": keystoneName,
            "secondaryRune": secondaryName,
            "runePage": runePage,
            "rank": clientRankFromRow(cachedRanks.get(puuid)) if puuid else None,
            "summonerLevel": getCachedSummonerLevel(regionSelect, puuid) if puuid else None,
            "mastery": getCachedMastery(regionSelect, puuid, p.get("championId")) if (puuid and p.get("championId")) else None,
        })

    queueId = safeInt(game.get("gameQueueConfigId"))
    if queueId in (400, 420, 430, 440, 490, 700):
        blueTeam = sortTeamByRole([p for p in participants if p.get("playerTeamID") == 100])
        redTeam = sortTeamByRole([p for p in participants if p.get("playerTeamID") == 200])
        others = [p for p in participants if p.get("playerTeamID") not in (100, 200)]
        participants = blueTeam + redTeam + others

    bans = {"blue": [], "red": []}
    for ban in game.get("bannedChampions") or []:
        if not isinstance(ban, dict):
            continue
        champName = champMap.get(str(ban.get("championId") or ""), "")
        if not champName:
            continue
        if ban.get("teamId") == 100:
            bans["blue"].append(champName)
        elif ban.get("teamId") == 200:
            bans["red"].append(champName)

    body = {
        "inGame": True,
        "gameID": str(game.get("gameId") or ""),
        "queueId": queueId,
        "queueType": QUEUE_LABELS.get(queueId, "Custom / Other"),
        "gameStartTime": safeInt(game.get("gameStartTime")),
        "gameLength": safeInt(game.get("gameLength")),
        "bans": bans,
        "participants": participants,
    }
    _LIVE_GAME_CACHE[cacheKey] = {"ts": now, "data": body}
    return jsonify(body)


@app.route('/getLiveDetails', methods=['POST'])
def getLiveDetails():
    """Lazy-fetch cached/Riot champion mastery and summoner level for a live lobby."""
    limitError = enforceIpLimit("getLiveDetails", heavy=False)
    if limitError:
        return limitError

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be JSON."}), 400

    regionSelect = payload.get("regionSelect")
    if regionSelect not in ALLOWED_REGIONS:
        return jsonify({"error": "Unsupported region."}), 400

    players = payload.get("players")
    if not isinstance(players, list) or len(players) > 10:
        return jsonify({"error": "players must be a list of at most 10 players."}), 400

    details = {}
    rateLimited = False
    for player in players:
        if not isinstance(player, dict):
            continue
        puuid = player.get("puuid") if isinstance(player.get("puuid"), str) else ""
        championId = safeInt(player.get("championId"))
        if not puuid:
            continue

        entry = {}
        if not rateLimited:
            cachedLevel = getCachedSummonerLevel(regionSelect, puuid)
            if isinstance(cachedLevel, int):
                entry["summonerLevel"] = cachedLevel
            else:
                allowed, _ = consumeEnrichBudget(1)
                if not allowed:
                    rateLimited = True
                else:
                    level = fetchSummonerLevelByPuuid(puuid, regionSelect, RIOTAPIKEY)
                    if isinstance(level, dict) and level.get("rateLimited"):
                        rateLimited = True
                    elif isinstance(level, int):
                        entry["summonerLevel"] = level

        if not rateLimited and championId:
            cachedMastery = getCachedMastery(regionSelect, puuid, championId)
            if isinstance(cachedMastery, dict):
                entry["mastery"] = cachedMastery
            else:
                allowed, _ = consumeEnrichBudget(1)
                if not allowed:
                    rateLimited = True
                else:
                    mastery = fetchChampionMasteryByPuuid(puuid, championId, regionSelect, RIOTAPIKEY)
                    if isinstance(mastery, dict) and mastery.get("rateLimited"):
                        rateLimited = True
                    elif isinstance(mastery, dict):
                        entry["mastery"] = mastery

        if entry:
            details[puuid] = entry

    return jsonify({"details": details, "rateLimited": rateLimited})


@app.route('/getItemIcons/<path:filename>', methods=['GET'])
def getItemIcons(filename):
    # send_from_directory safely rejects path traversal and missing files.
    return send_from_directory('./static/img/itemIcons', filename, max_age=86400)

@app.route('/getChampIcons/<path:filename>', methods=['GET'])
def getChampIcons(filename):
    return send_from_directory('./static/img/champIcons', filename, max_age=86400)

@app.route('/getSummonerIcons/<path:filename>', methods=['GET'])
def getSummonerIcons(filename):
    return send_from_directory('./static/img/summonerIcons', filename, max_age=86400)

@app.route('/getRuneIcons/<path:filename>', methods=['GET'])
def getRuneIcons(filename):
    return send_from_directory('./static/img/runeIcons', filename, max_age=86400)














# ==================================================================
# STRICTLY FOR TESTING
# TEST API ENDPOINT ONLY USED IN CONJUNCTION WITH noahpop77/Papy
# Disabled unless MTRACK_ENABLE_TEST_ENDPOINTS=1.
@app.route('/addMatch', methods=['POST'])
def addMatch():
    if not testEndpointsEnabled():
        return jsonify({"error": "Not found."}), 404

    matchData = request.get_json(silent=True)
    if not isinstance(matchData, dict):
        return jsonify({"error": "Request body must be JSON."}), 400

    injectMatchJsonIntoDatabase(matchData)
    return jsonify({
        'statusCode': "200",
        'body': "Request received and printed"
    })


@app.route('/printJson', methods=['POST'])
def print_json():
    if not testEndpointsEnabled():
        return jsonify({"error": "Not found."}), 404

    print(request.get_json(silent=True))
    return jsonify({
        'statusCode': "200",
        'body': "Request received and printed"
    })

# ==================================================================






# Run Server
if __name__ == '__main__':
    try:
        print(f"Running app at - {config['SITE']['address']}:{config['SITE']['port']}")
        app.run(
            debug=os.environ.get("FLASK_DEBUG") == "1",
            host=config['SITE']['address'],
            port=config['SITE']['port'],
        )

    except KeyboardInterrupt:
        sys.exit(0)