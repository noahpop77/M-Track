import requests
import psycopg2
import json
import os
import time
import itertools
from datetime import datetime
from configparser import ConfigParser
from .fetch import *
from urllib.parse import quote
import sys

# Config file initiators for use in getting API key from config.ini
file = "../config.ini"
config = ConfigParser()
config.read(file)

host = config['DATABASE']['host']
user = config['DATABASE']['user']
password = config['DATABASE']['password']
database = config['DATABASE']['database']

# Rune metadata is generated from Riot Data Dragon. Keep it in memory because
# every participant in every fetched match needs the same lookup.
_RUNE_PAGE_MAP = None
_CHAMP_ID_MAP = None
_SUMMONER_SPELL_MAP = None

# Lightweight in-memory TTL caches so live-game enrichment avoids hammering Riot.
_RANK_FLAGS_CACHE = {}       # puuid -> {"ts": float, "hotStreak": bool}
_MASTERY_CACHE = {}          # (region, puuid, champId) -> {"ts": float, "data": {"level": int, "points": int}}
_SUMMONER_LEVEL_CACHE = {}   # (region, puuid) -> {"ts": float, "level": int}

_RANK_FLAGS_TTL = 3600       # 1 hour
_MASTERY_TTL = 21600         # 6 hours
_SUMMONER_LEVEL_TTL = 21600  # 6 hours

ROLE_ORDER = ("TOP", "JG", "MID", "BOT", "SUP")

# Primary (and optional secondary) role priors for lane-sorting 5v5 live lobbies.
CHAMP_ROLES = {
    "Aatrox": ("TOP",), "Ahri": ("MID",), "Akali": ("MID", "TOP"), "Akshan": ("MID", "TOP"),
    "Alistar": ("SUP",), "Ambessa": ("TOP", "JG"), "Amumu": ("JG", "SUP"), "Anivia": ("MID",),
    "Annie": ("MID", "SUP"), "Aphelios": ("BOT",), "Ashe": ("BOT", "SUP"), "AurelionSol": ("MID",),
    "Aurora": ("MID", "TOP"), "Azir": ("MID",), "Bard": ("SUP",), "Belveth": ("JG",),
    "Blitzcrank": ("SUP",), "Brand": ("SUP", "JG", "MID"), "Braum": ("SUP",), "Briar": ("JG",),
    "Caitlyn": ("BOT",), "Camille": ("TOP", "SUP"), "Cassiopeia": ("MID", "TOP"), "Chogath": ("TOP", "MID"),
    "Corki": ("MID", "BOT"), "Darius": ("TOP",), "Diana": ("JG", "MID"), "DrMundo": ("TOP", "JG"),
    "Draven": ("BOT",), "Ekko": ("JG", "MID"), "Elise": ("JG", "SUP"), "Evelynn": ("JG",),
    "Ezreal": ("BOT",), "Fiddlesticks": ("JG", "SUP"), "Fiora": ("TOP",), "Fizz": ("MID",),
    "Galio": ("MID", "SUP"), "Gangplank": ("TOP",), "Garen": ("TOP",), "Gnar": ("TOP",),
    "Gragas": ("TOP", "JG", "MID"), "Graves": ("JG",), "Gwen": ("TOP", "JG"), "Hecarim": ("JG",),
    "Heimerdinger": ("TOP", "SUP", "MID"), "Hwei": ("MID", "SUP"), "Illaoi": ("TOP",), "Irelia": ("TOP", "MID"),
    "Ivern": ("JG",), "Janna": ("SUP",), "JarvanIV": ("JG",), "Jax": ("TOP", "JG"),
    "Jayce": ("TOP", "MID"), "Jhin": ("BOT",), "Jinx": ("BOT",), "KSante": ("TOP",),
    "Kaisa": ("BOT",), "Kalista": ("BOT",), "Karma": ("SUP", "MID"), "Karthus": ("JG", "BOT"),
    "Kassadin": ("MID",), "Katarina": ("MID",), "Kayle": ("TOP", "MID"), "Kayn": ("JG",),
    "Kennen": ("TOP",), "Khazix": ("JG",), "Kindred": ("JG",), "Kled": ("TOP",),
    "KogMaw": ("BOT",), "Leblanc": ("MID",), "LeeSin": ("JG",), "Leona": ("SUP",),
    "Lillia": ("JG",), "Lissandra": ("MID",), "Lucian": ("BOT",), "Lulu": ("SUP",),
    "Lux": ("SUP", "MID"), "Malphite": ("TOP", "SUP", "MID"), "Malzahar": ("MID",), "Maokai": ("SUP", "JG", "TOP"),
    "MasterYi": ("JG",), "Mel": ("MID", "SUP"), "Milio": ("SUP",), "MissFortune": ("BOT",),
    "MonkeyKing": ("JG", "TOP"), "Mordekaiser": ("TOP",), "Morgana": ("SUP", "MID", "JG"), "Naafiri": ("MID", "JG"),
    "Nami": ("SUP",), "Nasus": ("TOP",), "Nautilus": ("SUP",), "Neeko": ("SUP", "MID"),
    "Nidalee": ("JG",), "Nilah": ("BOT",), "Nocturne": ("JG",), "Nunu": ("JG",),
    "Olaf": ("TOP", "JG"), "Orianna": ("MID",), "Ornn": ("TOP",), "Pantheon": ("SUP", "MID", "JG", "TOP"),
    "Poppy": ("SUP", "JG", "TOP"), "Pyke": ("SUP",), "Qiyana": ("MID", "JG"), "Quinn": ("TOP",),
    "Rakan": ("SUP",), "Rammus": ("JG",), "RekSai": ("JG", "TOP"), "Rell": ("SUP",),
    "Renata": ("SUP",), "Renekton": ("TOP",), "Rengar": ("JG", "TOP"), "Riven": ("TOP",),
    "Rumble": ("TOP", "MID", "JG"), "Ryze": ("MID", "TOP"), "Samira": ("BOT",), "Sejuani": ("JG", "TOP"),
    "Senna": ("SUP", "BOT"), "Seraphine": ("SUP", "BOT", "MID"), "Sett": ("TOP",), "Shaco": ("JG", "SUP"),
    "Shen": ("TOP", "SUP"), "Shyvana": ("JG",), "Singed": ("TOP",), "Sion": ("TOP",),
    "Sivir": ("BOT",), "Skarner": ("JG", "TOP"), "Smolder": ("BOT", "MID", "TOP"), "Sona": ("SUP",),
    "Soraka": ("SUP",), "Swain": ("SUP", "MID", "BOT"), "Sylas": ("MID", "JG", "TOP"), "Syndra": ("MID",),
    "TahmKench": ("TOP", "SUP"), "Taliyah": ("JG", "MID"), "Talon": ("JG", "MID"), "Taric": ("SUP",),
    "Teemo": ("TOP", "JG"), "Thresh": ("SUP",), "Tristana": ("BOT", "MID"), "Trundle": ("JG", "TOP"),
    "Tryndamere": ("TOP",), "TwistedFate": ("MID",), "Twitch": ("BOT",), "Udyr": ("JG", "TOP"),
    "Urgot": ("TOP",), "Varus": ("BOT",), "Vayne": ("BOT", "TOP"), "Veigar": ("MID", "BOT"),
    "Velkoz": ("SUP", "MID"), "Vex": ("MID",), "Vi": ("JG",), "Viego": ("JG",),
    "Viktor": ("MID",), "Vladimir": ("MID", "TOP"), "Volibear": ("JG", "TOP"), "Warwick": ("JG", "TOP"),
    "Xayah": ("BOT",), "Xerath": ("SUP", "MID"), "XinZhao": ("JG",), "Yasuo": ("MID", "BOT", "TOP"),
    "Yone": ("MID", "TOP"), "Yorick": ("TOP",), "Yunara": ("BOT",), "Yuumi": ("SUP",),
    "Zaahen": ("TOP", "JG"), "Zac": ("JG", "TOP", "SUP"), "Zed": ("MID", "JG"), "Zeri": ("BOT",),
    "Ziggs": ("BOT", "MID"), "Zilean": ("SUP", "MID"), "Zoe": ("MID",), "Zyra": ("SUP", "JG"),
}


def setCachedRankFlags(puuid, hotStreak):
    if puuid:
        _RANK_FLAGS_CACHE[puuid] = {"ts": time.time(), "hotStreak": bool(hotStreak)}


def getCachedRankFlags(puuid):
    entry = _RANK_FLAGS_CACHE.get(puuid) if puuid else None
    if entry and (time.time() - entry["ts"]) < _RANK_FLAGS_TTL:
        return {"hotStreak": entry["hotStreak"]}
    return {}


def getCachedMastery(region, puuid, championId):
    entry = _MASTERY_CACHE.get((region, puuid, str(championId)))
    if entry and (time.time() - entry["ts"]) < _MASTERY_TTL:
        return entry["data"]
    return None


def getCachedSummonerLevel(region, puuid):
    entry = _SUMMONER_LEVEL_CACHE.get((region, puuid))
    if entry and (time.time() - entry["ts"]) < _SUMMONER_LEVEL_TTL:
        return entry["level"]
    return None


def fetchChampionMasteryByPuuid(puuid, championId, region, RIOTAPIKEY):
    """Fetch champion mastery (level + points) for one player/champion, cached."""
    if region not in ("na1", "euw1", "eun1") or not puuid or not championId or not RIOTAPIKEY:
        return None
    cached = getCachedMastery(region, puuid, championId)
    if cached is not None:
        return cached
    try:
        response = requests.get(
            f"https://{region}.api.riotgames.com/lol/champion-mastery/v4/champion-masteries/by-puuid/"
            f"{quote(puuid, safe='')}/by-champion/{quote(str(championId), safe='')}?api_key={RIOTAPIKEY}",
            timeout=10,
        )
        if response.status_code == 404:
            data = {"level": 0, "points": 0}
            _MASTERY_CACHE[(region, puuid, str(championId))] = {"ts": time.time(), "data": data}
            return data
        if response.status_code == 429:
            return {"rateLimited": True}
        response.raise_for_status()
        payload = response.json()
    except (requests.exceptions.RequestException, ValueError):
        return None

    data = {
        "level": int(payload.get("championLevel") or 0),
        "points": int(payload.get("championPoints") or 0),
    }
    _MASTERY_CACHE[(region, puuid, str(championId))] = {"ts": time.time(), "data": data}
    return data


def fetchSummonerLevelByPuuid(puuid, region, RIOTAPIKEY):
    """Fetch a player's summonerLevel via Summoner-V4, cached."""
    if region not in ("na1", "euw1", "eun1") or not puuid or not RIOTAPIKEY:
        return None
    cached = getCachedSummonerLevel(region, puuid)
    if cached is not None:
        return cached
    try:
        response = requests.get(
            f"https://{region}.api.riotgames.com/lol/summoner/v4/summoners/by-puuid/"
            f"{quote(puuid, safe='')}?api_key={RIOTAPIKEY}",
            timeout=10,
        )
        if response.status_code == 429:
            return {"rateLimited": True}
        response.raise_for_status()
        payload = response.json()
    except (requests.exceptions.RequestException, ValueError):
        return None

    level = payload.get("summonerLevel")
    if isinstance(level, (int, float)):
        level = int(level)
        _SUMMONER_LEVEL_CACHE[(region, puuid)] = {"ts": time.time(), "level": level}
        return level
    return None


def _roleScoreForPlayer(player, role):
    champ = player.get("Champ") or ""
    if champ == "FiddleSticks":
        champ = "Fiddlesticks"
    roles = CHAMP_ROLES.get(champ, ())
    score = 0
    if role in roles:
        idx = roles.index(role)
        score += (12, 7, 4, 2)[min(idx, 3)]

    spells = {player.get("summonerSpell1"), player.get("summonerSpell2")}
    if "Smite" in spells:
        score += 100 if role == "JG" else -40
    elif role == "JG":
        score -= 20

    if role == "TOP" and "Teleport" in spells:
        score += 2
    if role == "SUP" and "Exhaust" in spells:
        score += 2
    if role == "BOT" and ("Heal" in spells or "Barrier" in spells or "Cleanse" in spells):
        score += 2
    return score


def sortTeamByRole(team):
    """Order a 5-player team TOP -> JG -> MID -> BOT -> SUP using Smite + champ role priors."""
    if len(team) != 5:
        return team

    bestPerm = None
    bestScore = -10**9
    for perm in itertools.permutations(range(5)):
        total = sum(_roleScoreForPlayer(team[idx], ROLE_ORDER[slot]) for slot, idx in enumerate(perm))
        if total > bestScore:
            bestScore = total
            bestPerm = perm

    ordered = []
    for slot, idx in enumerate(bestPerm):
        entry = team[idx]
        entry["role"] = ROLE_ORDER[slot]
        ordered.append(entry)
    return ordered


def loadChampIdMap():
    """Invert static/img/champs.json so Spectator-V5 numeric championIds map to names."""
    global _CHAMP_ID_MAP
    if _CHAMP_ID_MAP is None:
        baseDir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(baseDir, 'flask', 'static', 'img', 'champs.json')
        try:
            with open(path, 'r') as f:
                raw = json.load(f)
            _CHAMP_ID_MAP = {str(cid): name for name, cid in raw.items()}
        except (OSError, ValueError):
            _CHAMP_ID_MAP = {}
    return _CHAMP_ID_MAP


def loadSummonerSpellMap():
    global _SUMMONER_SPELL_MAP
    if _SUMMONER_SPELL_MAP is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'summonerSpellMapping.json')
        try:
            with open(path, 'r') as f:
                _SUMMONER_SPELL_MAP = json.load(f)
        except (OSError, ValueError):
            _SUMMONER_SPELL_MAP = {}
    return _SUMMONER_SPELL_MAP


def fetchActiveGameByPuuid(puuid, region, RIOTAPIKEY):
    """Fetch a player's active game via Riot Spectator-V5 on the platform host."""
    if region not in ("na1", "euw1", "eun1") or not puuid or not RIOTAPIKEY:
        return {"status": "error"}

    try:
        response = requests.get(
            f"https://{region}.api.riotgames.com/lol/spectator/v5/active-games/by-summoner/"
            f"{quote(puuid, safe='')}?api_key={RIOTAPIKEY}",
            timeout=10,
        )
        if response.status_code == 404:
            return {"status": "not_in_game"}
        if response.status_code == 429:
            return {"status": "rate_limited"}
        response.raise_for_status()
        data = response.json()
    except (requests.exceptions.RequestException, ValueError):
        return {"status": "error"}

    if not isinstance(data, dict):
        return {"status": "error"}
    return {"status": "ok", "game": data}


def loadRunePageMap():
    global _RUNE_PAGE_MAP
    if _RUNE_PAGE_MAP is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'runePageMap.json')
        try:
            with open(path, 'r') as file:
                _RUNE_PAGE_MAP = json.load(file)
        except (OSError, ValueError):
            _RUNE_PAGE_MAP = {"trees": {}, "runes": {}, "shards": {}}
    return _RUNE_PAGE_MAP


def buildRunePage(perks, runeMap=None):
    """Turn Riot's raw perks object (Match-V5 styles or Spectator-V5 perkIds) into a render-ready rune page."""
    if not isinstance(perks, dict):
        return None

    runeMap = runeMap or loadRunePageMap()
    styles = perks.get('styles')

    def runeEntry(perkId):
        info = runeMap.get('runes', {}).get(str(perkId))
        if not info:
            return None
        return {"id": perkId, "name": info.get('name', ''), "icon": info.get('icon', '')}

    if isinstance(styles, list) and styles:
        def buildStyle(style):
            if not isinstance(style, dict):
                return None
            treeId = style.get('style')
            tree = runeMap.get('trees', {}).get(str(treeId), {})
            runes = []
            for selection in style.get('selections') or []:
                if isinstance(selection, dict):
                    rune = runeEntry(selection.get('perk'))
                    if rune:
                        runes.append(rune)
            if not tree and not runes:
                return None
            return {
                "id": treeId,
                "name": tree.get('name', ''),
                "icon": tree.get('icon', ''),
                "runes": runes,
            }

        primary = buildStyle(styles[0])
        if not primary:
            return None
        secondary = buildStyle(styles[1]) if len(styles) > 1 else None

        statPerks = perks.get('statPerks') if isinstance(perks.get('statPerks'), dict) else {}
        shards = []
        for key in ('offense', 'flex', 'defense'):
            shardId = statPerks.get(key)
            info = runeMap.get('shards', {}).get(str(shardId))
            if info:
                shards.append({"id": shardId, "name": info.get('name', ''), "icon": info.get('icon', '')})

        return {"primary": primary, "secondary": secondary, "shards": shards}

    # Spectator-V5 returns flat perkIds + perkStyle + perkSubStyle instead of styles[].
    perkIds = perks.get('perkIds')
    if not isinstance(perkIds, list) or not perkIds:
        return None

    treesMap = runeMap.get('trees', {})
    runesMap = runeMap.get('runes', {})
    shardsMap = runeMap.get('shards', {})

    primaryStyleId = perks.get('perkStyle')
    secondaryStyleId = perks.get('perkSubStyle')
    primaryTree = treesMap.get(str(primaryStyleId), {})
    secondaryTree = treesMap.get(str(secondaryStyleId), {})
    primaryTreeName = primaryTree.get('name', '')
    secondaryTreeName = secondaryTree.get('name', '')

    primaryRunes = []
    secondaryRunes = []
    shards = []

    for index, perkId in enumerate(perkIds):
        key = str(perkId)
        shardInfo = shardsMap.get(key)
        if shardInfo:
            shards.append({"id": perkId, "name": shardInfo.get('name', ''), "icon": shardInfo.get('icon', '')})
            continue

        runeInfo = runesMap.get(key)
        if not runeInfo:
            continue
        entry = {"id": perkId, "name": runeInfo.get('name', ''), "icon": runeInfo.get('icon', '')}
        runeTreeName = runeInfo.get('tree', '')

        if primaryTreeName and runeTreeName == primaryTreeName:
            primaryRunes.append(entry)
        elif secondaryTreeName and runeTreeName == secondaryTreeName:
            secondaryRunes.append(entry)
        elif index < 4:
            primaryRunes.append(entry)
        elif index < 6:
            secondaryRunes.append(entry)

    if not primaryTree and not primaryRunes:
        return None

    primary = {
        "id": primaryStyleId,
        "name": primaryTreeName,
        "icon": primaryTree.get('icon', ''),
        "runes": primaryRunes,
    }
    secondary = (
        {
            "id": secondaryStyleId,
            "name": secondaryTreeName,
            "icon": secondaryTree.get('icon', ''),
            "runes": secondaryRunes,
        }
        if (secondaryTree or secondaryRunes)
        else None
    )

    return {"primary": primary, "secondary": secondary, "shards": shards}


def regionToPlatform(region):
    if region == "na1":
        return "americas"
    if region in ("euw1", "eun1"):
        return "europe"
    return None


# Takes in a total amount of seconds of game timer and converts it to minute and second format
# Ex: formatted_time = 30:12
def getGameTime(durationInSeconds):
    # Convert seconds to minutes and round using modulo
    minutes = durationInSeconds // 60
    rounded_minutes = minutes % 60
    rounded_seconds = durationInSeconds % 60
    # Format the output as "mm:ss"
    formatted_time = f"{rounded_minutes:02d}:{rounded_seconds:02d}"
    return formatted_time

# Riot API gives linux epoc time in milliseconds so you have to divide their time by 1000 and then convert THAT time with the fromtimestamp function which takes seconds.
def convert_unix_to_date(unix_timestamp):
    dt = datetime.fromtimestamp(unix_timestamp/1000)
    # Format the datetime object to include only day, month, and year
    formatted_date = dt.strftime('%Y-%m-%d')
    return formatted_date

# Uses riotID, summonerName and PUUID as required data fields for the db table of mtrack.riotIDData which contains riotID account information.
def insertDatabaseRiotID(riotID, riotIDPuuid):
    
    connection = None
    cursor = None

    try:
        # Establish a connection to the PostgreSQL server
        connection = psycopg2.connect(
            host=host,
            user=user,
            password=password,
            database=database
        )

        if connection:
            # Create a cursor object to interact with the database
            cursor = connection.cursor()

            try:
                # Avoid creating duplicate rows that only differ in casing.
                cursor.execute(
                    'SELECT 1 FROM "riotIDData" WHERE LOWER("riotID") = LOWER(%s) LIMIT 1',
                    (riotID,),
                )
                if cursor.fetchone() is None:
                    query = (
                        'INSERT INTO "riotIDData" '
                        '("riotID", "puuid") '
                        'VALUES '
                        '(%s, %s) '
                        'ON CONFLICT ("riotID") DO NOTHING;'
                    )
                    data = (riotID, riotIDPuuid)
                    cursor.execute(query, data)

            except IndexError:
                pass

            except psycopg2.Error as e:
                if e.pgcode == '23505':  # Unique violation error code in PostgreSQL
                    pass
                else:
                    print(e)

            connection.commit()

    except psycopg2.Error as e:
        print(f"Error connecting to PostgreSQL Server: {e}")

    finally:
        if cursor is not None:
            cursor.close()
        if connection is not None:
            connection.close()

# Insert match history into PostgreSQL
def insertDatabaseMatchHistory(matchHistoryGames):
    try:
        # Establish a connection to the PostgreSQL server
        connection = psycopg2.connect(
            host=host,
            user=user,
            password=password,
            database=database
        )

        if connection:
            # Create a cursor object to interact with the database
            cursor = connection.cursor()
            try:
                for game in matchHistoryGames:
                    try:
                        participantList = json.dumps(game['gamedata']['participants'])
                        matchDataList = json.dumps(game['matchData'])
                    except:
                        return None
                    # Skip if this game is already stored for the player under any casing.
                    cursor.execute(
                        'SELECT 1 FROM "matchHistory" WHERE "gameID" = %s AND LOWER("riotID") = LOWER(%s) LIMIT 1',
                        (game['gamedata']['gameID'], game['gamedata']['riotID']),
                    )
                    if cursor.fetchone() is not None:
                        continue

                    query = (
                        'INSERT INTO "matchHistory" '
                        '("gameID", "gameVer", "riotID", "gameDurationMinutes", "gameCreationTimestamp", "gameEndTimestamp", "queueType", "gameDate", "participants", "matchData") '
                        'VALUES '
                        '(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) '
                        'ON CONFLICT ("gameID", "riotID") DO NOTHING'
                    )

                    data = (
                        game['gamedata']['gameID'],
                        game['gamedata']['gameVer'],
                        game['gamedata']['riotID'],
                        game['gamedata']['gameDurationMinutes'],
                        game['gamedata']['gameCreationTimestamp'],
                        game['gamedata']['gameEndTimestamp'],
                        game['gamedata']['queueType'],
                        game['gamedata']['gameDate'],
                        participantList,
                        matchDataList
                    )
                    cursor.execute(query, data)

            except IndexError:
                pass

            except psycopg2.Error as e:
                if e.pgcode == '23505':  # Unique violation error code in PostgreSQL
                    print(e)
                    pass
                else:
                    print(e)

            # Commit the changes
            connection.commit()

    except psycopg2.Error as e:
        print(f"Error connecting to PostgreSQL Server: {e}")

    finally:
        # Close the cursor and connection when done
        if 'connection' in locals() and connection:
            cursor.close()
            connection.close()

# Insert ranked info into PostgreSQL
def insertDatabaseRankedInfo(puuid, summonerID, riotID, tier, rank, leaguePoints, queueType, wins, losses):
    try:
        # Establish a connection to the PostgreSQL server
        connection = psycopg2.connect(
            host=host,
            user=user,
            password=password,
            database=database
        )

        if connection:
            # Create a cursor object to interact with the database
            cursor = connection.cursor()

            try:
                query = (
                    'INSERT INTO "summonerRankedInfo" '
                    '("encryptedPUUID", "summonerID", "riotID", "tier", "rank", "leaguePoints", "queueType", "wins", "losses") '
                    'VALUES '
                    '(%s, %s, %s, %s, %s, %s, %s, %s, %s) '
                    'ON CONFLICT ("encryptedPUUID") DO UPDATE SET '
                    '"summonerID" = EXCLUDED."summonerID", '
                    '"riotID" = EXCLUDED."riotID", '
                    '"tier" = EXCLUDED."tier", '
                    '"rank" = EXCLUDED."rank", '
                    '"leaguePoints" = EXCLUDED."leaguePoints", '
                    '"queueType" = EXCLUDED."queueType", '
                    '"wins" = EXCLUDED."wins", '
                    '"losses" = EXCLUDED."losses";'
                )

                data = (
                    puuid,
                    summonerID,
                    riotID,
                    tier,
                    rank,
                    leaguePoints,
                    queueType,
                    wins,
                    losses
                )
                cursor.execute(query, data)

            except IndexError:
                pass

            except psycopg2.Error as e:
                if e.pgcode == '23505':  # Unique violation error code in PostgreSQL
                    pass
                else:
                    print(e)

            connection.commit()

    except psycopg2.Error as e:
        print(f"Error connecting to PostgreSQL Server: {e}")

    finally:
        # Close the cursor and connection when done
        if 'connection' in locals() and connection:
            cursor.close()
            connection.close()

def rankIsUnranked(rankData):
    if not rankData:
        return True
    data = rankData[0] if isinstance(rankData, list) else rankData
    if not isinstance(data, dict):
        return True
    return str(data.get('tier', '')).upper() == 'UNRANKED'


# Refresh one participant's Ranked Solo/Duo entry. Returns a client-ready rank
# dict, "UNRANKED" when Riot has no solo queue entry, or None on a failed call.
# A 429 is reported separately so callers can stop instead of hammering Riot.
def queryRankedInfoByPuuid(encryptedSummonerPUUID, region, riotID, RIOTAPIKEY):
    if not encryptedSummonerPUUID:
        return None
    if region not in ("na1", "euw1", "eun1"):
        return None

    try:
        ranked_info_response = requests.get(
            f"https://{region}.api.riotgames.com/lol/league/v4/entries/by-puuid/"
            f"{quote(encryptedSummonerPUUID, safe='')}?api_key={RIOTAPIKEY}",
            timeout=15,
        )
        if ranked_info_response.status_code == 429:
            return {"rateLimited": True}
        ranked_info_response.raise_for_status()
        rankedInfo = ranked_info_response.json()
    except (requests.exceptions.RequestException, ValueError):
        return None

    if not isinstance(rankedInfo, list):
        return None

    soloQueueRankInfo = None
    for entry in rankedInfo:
        if isinstance(entry, dict) and entry.get("queueType") == "RANKED_SOLO_5x5":
            soloQueueRankInfo = entry
            break

    if not soloQueueRankInfo:
        # Cache the negative result so an unranked player is not queried again
        # every time a scoreboard is expanded.
        insertDatabaseRankedInfo(
            encryptedSummonerPUUID,
            "",
            riotID,
            "UNRANKED",
            "",
            0,
            "RANKED_SOLO_5x5",
            0,
            0,
        )
        return "UNRANKED"

    rankData = {
        "encryptedPUUID": encryptedSummonerPUUID,
        "summonerID": soloQueueRankInfo.get("leagueId", ""),
        "riotID": riotID,
        "tier": soloQueueRankInfo.get("tier", ""),
        "rank": soloQueueRankInfo.get("rank", ""),
        "leaguePoints": soloQueueRankInfo.get("leaguePoints", 0),
        "queueType": soloQueueRankInfo.get("queueType", "RANKED_SOLO_5x5"),
        "wins": soloQueueRankInfo.get("wins", 0),
        "losses": soloQueueRankInfo.get("losses", 0),
        "hotStreak": bool(soloQueueRankInfo.get("hotStreak", False)),
    }
    setCachedRankFlags(encryptedSummonerPUUID, rankData["hotStreak"])

    insertDatabaseRankedInfo(
        rankData["encryptedPUUID"],
        rankData["summonerID"],
        rankData["riotID"],
        rankData["tier"],
        rankData["rank"],
        rankData["leaguePoints"],
        rankData["queueType"],
        rankData["wins"],
        rankData["losses"],
    )

    return rankData


def queryRankedInfo(encryptedSummonerPUUID, region, riotID, RIOTAPIKEY):
    result = queryRankedInfoByPuuid(encryptedSummonerPUUID, region, riotID, RIOTAPIKEY)
    if isinstance(result, dict):
        if result.get("rateLimited"):
            return "Riot rate limit reached."
        return "Ranked information inserted successfully."
    if result == "UNRANKED":
        return "No Ranked Solo/Duo data found for this summoner."
    return "Could not retrieve ranked information."

# Query riotID information from Riot API
def queryRiotIDInfo(riotGameName, riotTagLine, region, RIOTAPIKEY):
    if region == "na1":
        platform = "americas"
    elif region in ("euw1", "eun1"):
        platform = "europe"
    else:
        return None

    try:
        response = requests.get(
            f"https://{platform}.api.riotgames.com/riot/account/v1/accounts/by-riot-id/"
            f"{quote(riotGameName, safe='')}/{quote(riotTagLine, safe='')}?api_key={RIOTAPIKEY}",
            timeout=15,
        )
        response.raise_for_status()
        riotIDData = response.json()
    except (requests.exceptions.RequestException, ValueError):
        return None

    return riotIDData.get('puuid')



def fetchMatchById(matchID, region, RIOTAPIKEY):
    """Fetch one match from Riot. Used to backfill full rune pages for older rows."""
    platform = regionToPlatform(region)
    if not platform or not matchID:
        return None

    try:
        response = requests.get(
            f"https://{platform}.api.riotgames.com/lol/match/v5/matches/{quote(matchID, safe='')}"
            f"?api_key={RIOTAPIKEY}",
            timeout=15,
        )
        response.raise_for_status()
        matchData = response.json()
    except (requests.exceptions.RequestException, ValueError):
        return None

    return matchData if isinstance(matchData, dict) else None


def extractParticipantBans(matchJson, champMap=None):
    """Map each team's bans (ordered by pickTurn) to its participant PUUIDs.

    Note: Riot Match-V5 attaches bans per team rather than by puuid, so each
    team's sorted pickTurn bans are paired 1:1 with that team's participants.
    """
    if not isinstance(matchJson, dict):
        return {}
    info = matchJson.get('info') or {}
    teams = info.get('teams') or []
    participants = info.get('participants') or []
    if not teams or not participants:
        return {}

    champMap = champMap or loadChampIdMap()
    playersByTeam = {}
    for p in participants:
        if not isinstance(p, dict):
            continue
        teamId = p.get('teamId')
        puuid = p.get('puuid')
        if teamId is not None and puuid:
            playersByTeam.setdefault(teamId, []).append(puuid)

    bansByPuuid = {}
    for team in teams:
        if not isinstance(team, dict):
            continue
        teamId = team.get('teamId')
        teamPlayers = playersByTeam.get(teamId) or []
        rawBans = [b for b in (team.get('bans') or []) if isinstance(b, dict)]
        rawBans.sort(key=lambda b: b.get('pickTurn', 0))
        for idx, puuid in enumerate(teamPlayers):
            if idx < len(rawBans):
                champId = rawBans[idx].get('championId')
                bansByPuuid[puuid] = champMap.get(str(champId), "") if champId and champId != -1 else ""
            else:
                bansByPuuid[puuid] = ""
    return bansByPuuid


def updateMatchRunePages(gameID, runePagesByPuuid, bansByPuuid=None):
    """Persist backfilled rune pages (and bans) so each match is only fetched once."""
    if not gameID or (not runePagesByPuuid and not bansByPuuid):
        return 0

    bansByPuuid = bansByPuuid or {}
    runePagesByPuuid = runePagesByPuuid or {}

    connection = None
    cursor = None
    try:
        connection = psycopg2.connect(
            host=host,
            user=user,
            password=password,
            database=database,
        )
        cursor = connection.cursor()
        cursor.execute(
            'SELECT "riotID", "matchData", "participants" FROM "matchHistory" WHERE "gameID" = %s',
            (gameID,),
        )
        rows = cursor.fetchall()
        updatedRows = 0

        for riotID, storedMatchData, storedParticipants in rows:
            matchData = storedMatchData
            participants = storedParticipants
            if isinstance(matchData, str):
                try:
                    matchData = json.loads(matchData)
                except ValueError:
                    continue
            if isinstance(participants, str):
                try:
                    participants = json.loads(participants)
                except ValueError:
                    participants = []
            if not isinstance(matchData, list):
                continue

            changed = False
            for index, participant in enumerate(matchData):
                if not isinstance(participant, dict):
                    continue
                puuid = participant.get('puuid')
                if not puuid and isinstance(participants, list) and index < len(participants):
                    puuid = participants[index]
                if puuid in runePagesByPuuid:
                    participant['puuid'] = puuid
                    participant['runePage'] = runePagesByPuuid[puuid]
                    changed = True
                if puuid in bansByPuuid:
                    participant['puuid'] = puuid
                    participant['ban'] = bansByPuuid[puuid]
                    changed = True

            if changed:
                cursor.execute(
                    'UPDATE "matchHistory" SET "matchData" = %s WHERE "gameID" = %s AND "riotID" = %s',
                    (json.dumps(matchData), gameID, riotID),
                )
                updatedRows += 1

        connection.commit()
        return updatedRows

    except psycopg2.Error as e:
        print(f"Error connecting to PostgreSQL Server: {e}")
        return 0

    finally:
        if cursor is not None:
            cursor.close()
        if connection is not None:
            connection.close()


# It doesnt just do a unique id check both ways but it checks to see what elements from list 2 are NOT in list 1. This way it only checks to see what game IDs are not in the database and not what ids in the database are in the past 20 game IDs searched.
# It doesnt just do a unique id check both ways but it checks to see what elements from list 2 are NOT in list 1.
def findUniqueIDs(list1, list2):
    if list1 is None:
        list1 = []  # Ensure list1 is an empty list if None
    
    # Convert the lists to sets for efficient comparison
    set1 = set(list1)
    set2 = set(list2)
    
    # Find the elements in list2 that are not in list1
    uniqueIDs = set2 - set1
    
    # Convert the result back to a list
    uniqueIDsList = list(uniqueIDs)
    return uniqueIDsList


# Splits a full riotID into its components of a gameName and a tag
# Useful tool
def riotSplitID(fullRiotID):
    # Splitting the string at the '#' symbol
    name_parts = fullRiotID.split("#")

    # Extracting the parts
    gamename = name_parts[0]
    tag = name_parts[1] if len(name_parts) > 1 else None
    return gamename, tag






def mtrack(riotID, puuid, region, APIKEY, reqCount, startPosition=0):
    
    # Gets a list of the last 20(reqCount variable) matches associated with the specified puuid
    # start=10&count=20

    if region == "na1":
        platform = "americas"
    elif region in ("euw1", "eun1"):
        platform = "europe"
    else:
        return 0

    try:
        matches = requests.get(
            f"https://{platform}.api.riotgames.com/lol/match/v5/matches/by-puuid/{quote(puuid, safe='')}/ids"
            f"?queue=420&start={startPosition}&count={reqCount}&api_key={APIKEY}",
            timeout=15,
        )
        matches.raise_for_status()
        matchIDs = matches.json()
    except (requests.exceptions.RequestException, ValueError):
        return 0

    
    # Gets the mapping information for items and summoners to map their IDs to their Names
    try:
        current_directory = os.path.dirname(os.path.abspath(__file__))
        summonerPath = os.path.join(current_directory, 'summonerSpellMapping.json')
        itemPath = os.path.join(current_directory, 'items.json')
        runePath = os.path.join(current_directory, 'runes.json')
        
        # Opening mapping file for summoner spells
        with open(summonerPath, 'r') as file:
            summonerIcons = json.load(file)

        # Loads item id mappings
        with open(itemPath, 'r') as file:
            itemIcons = json.load(file)
        
        # Loads rune id mappings
        with open(runePath, 'r') as file:
            runeIcons = json.load(file)

    except:
        print(
            '''
            Mapping File Not Found...
            Please put mapping file in the same directory as the update.py file so it can populat the database properly.
            '''
            )
        exit(1)
    
    # Riot returns a list of match IDs directly.
    matchList = matchIDs if isinstance(matchIDs, list) else []

    # Gets the IDs for summonerName from the DB as a list of gameIDs
    gameIDsFromDB = fetchGameIDsFromDB(riotID)
    # Gets the unique IDs between the past 20 matches in the request that was made and all all of the IDs that are associated with the summoner searched in the DB
    # This might prove to be a performance issue if the DB accumulates enough entries on a single user the search will take long?

    uniqueGameIDs = findUniqueIDs(gameIDsFromDB, matchList)

    # Itterates through Match ID list and gets match data
    # Appends it to a new dictionary
    matchData = []

    for matchID in uniqueGameIDs:
        try:
            response = requests.get(
                f"https://{platform}.api.riotgames.com/lol/match/v5/matches/{quote(matchID, safe='')}?api_key={APIKEY}",
                timeout=15,
            )
            response.raise_for_status()
            matchData.append(response.json())
        except (requests.exceptions.RequestException, ValueError):
            continue

        
    
    history = {}
    gameData = []
    for i in matchData:
        history = {}
        queueType = "Not Ranked"
        try:
            if i['info']['queueId'] == 420:
                queueType = "Ranked Solo/Duo"
        except KeyError:
            pass
        
        try:
            date = convert_unix_to_date(i['info']['gameCreation'])
        except:
            continue

        try:
            history = {
                'gamedata': {
                    'gameID': i['metadata']['matchId'], 
                    'gameVer': i['info']['gameVersion'],
                    #'userSummoner': profileData['name'],
                    'riotID': riotID,
                    'gameDurationMinutes': getGameTime(i['info']['gameDuration']),
                    'gameCreationTimestamp': i['info']['gameCreation'],
                    'gameEndTimestamp': i['info']['gameEndTimestamp'],
                    'queueType': queueType,
                    'gameDate': date,
                    'participants': i['metadata']['participants']                        
                },
                'matchData' : []
            }
            bansByPuuid = extractParticipantBans(i)
            for participant in i['info']['participants']:
                puuid = participant.get('puuid', '')
                newEntry = {
                    "riotID": f'{participant["riotIdGameName"]}#{participant["riotIdTagline"]}',
                    "puuid": puuid,
                    "playerTeamID": participant['teamId'],
                    "Champ": participant['championName'],
                    "kills": participant['kills'],
                    "deaths": participant['deaths'],
                    "assists": participant['assists'],
                    "champLevel": participant['champLevel'],
                    "goldEarned": participant['goldEarned'],
                    "summonerSpell1": summonerIcons[str(participant['summoner1Id'])],
                    "summonerSpell2": summonerIcons[str(participant['summoner2Id'])],
                    "visionScore": participant['visionScore'],
                    "totalCS": int(participant['totalMinionsKilled'] + participant['neutralMinionsKilled']),
                    "item0": translateItemCodesToNames(itemIcons, str(participant['item0'])),
                    "item1": translateItemCodesToNames(itemIcons, str(participant['item1'])),
                    "item2": translateItemCodesToNames(itemIcons, str(participant['item2'])),
                    "item3": translateItemCodesToNames(itemIcons, str(participant['item3'])),
                    "item4": translateItemCodesToNames(itemIcons, str(participant['item4'])),
                    "item5": translateItemCodesToNames(itemIcons, str(participant['item5'])),
                    "item6": translateItemCodesToNames(itemIcons, str(participant['item6'])),
                    "win": participant['win'],
                    "keystone": translateItemCodesToNames(runeIcons, str(participant['perks']['styles'][0]['selections'][0]['perk'])),
                    "secondaryRune": translateItemCodesToNames(runeIcons, str(participant['perks']['styles'][1]['style'])),
                    "runePage": buildRunePage(participant.get('perks')),
                    "ban": bansByPuuid.get(puuid, ""),
                }
                
                history['matchData'].append(newEntry)
        
        except KeyError:
            pass

        if len(history.get('matchData', [])) > 1:
            gameData.append(history)

    insertDatabaseMatchHistory(gameData)

    return 200

def translateItemCodesToNames(itemIcons, itemId):
    try:
        return str(itemIcons[itemId])
    except:
        # Handle the error (e.g., return a default icon or log the issue)
        return "PlaceholderItem"

def injectMatchJsonIntoDatabase(matchData):
    history = {}
    gameData = []

    current_directory = os.path.dirname(os.path.abspath(__file__))
    summonerPath = os.path.join(current_directory, 'summonerSpellMapping.json')
    itemPath = os.path.join(current_directory, 'items.json')
    runePath = os.path.join(current_directory, 'runes.json')
    
    # Opening mapping file for summoner spells
    with open(summonerPath, 'r') as file:
        summonerIcons = json.load(file)
    # Loads item id mappings
    with open(itemPath, 'r') as file:
        itemIcons = json.load(file)
    
    # Loads rune id mappings
    with open(runePath, 'r') as file:
        runeIcons = json.load(file)

        
    queueType = "Not Ranked"
    try:
        if matchData['info']['queueId'] == 420:
            queueType = "Ranked Solo/Duo"
    except KeyError:
        pass
    
    try:
        date = convert_unix_to_date(matchData['info']['gameCreation'])
    except:
        pass

    try:
        history = {
            'gamedata': {
                'gameID': matchData['metadata']['matchId'], 
                'gameVer': matchData['info']['gameVersion'],
                #'userSummoner': profileData['name'],
                'riotID': f"{matchData['info']['participants'][0]['riotIdGameName']}#{matchData['info']['participants'][0]['riotIdTagline']}",
                'gameDurationMinutes': getGameTime(int(matchData['info']['gameDuration'])),
                'gameCreationTimestamp': matchData['info']['gameCreation'],
                'gameEndTimestamp': matchData['info']['gameEndTimestamp'],
                'queueType': queueType,
                'gameDate': date,
                'participants': matchData['metadata']['participants']                        
            },
            'matchData' : []
        }
        
        bansByPuuid = extractParticipantBans(matchData)
        for participant in matchData['info']['participants']:
            puuid = participant.get('puuid', '')
            newEntry = {
                "riotID": f'{participant["riotIdGameName"]}#{participant["riotIdTagline"]}',
                "puuid": puuid,
                "playerTeamID": participant['teamId'],
                "Champ": participant['championName'],
                "kills": participant['kills'],
                "deaths": participant['deaths'],
                "assists": participant['assists'],
                "champLevel": participant['champLevel'],
                "goldEarned": participant['goldEarned'],
                "summonerSpell1": summonerIcons[str(participant['summoner1Id'])],
                "summonerSpell2": summonerIcons[str(participant['summoner2Id'])],
                "visionScore": participant['visionScore'],
                "totalCS": int(participant['totalMinionsKilled'] + participant['neutralMinionsKilled']),
                "item0": translateItemCodesToNames(itemIcons, str(participant['item0'])),
                "item1": translateItemCodesToNames(itemIcons, str(participant['item1'])),
                "item2": translateItemCodesToNames(itemIcons, str(participant['item2'])),
                "item3": translateItemCodesToNames(itemIcons, str(participant['item3'])),
                "item4": translateItemCodesToNames(itemIcons, str(participant['item4'])),
                "item5": translateItemCodesToNames(itemIcons, str(participant['item5'])),
                "item6": translateItemCodesToNames(itemIcons, str(participant['item6'])),
                "win": participant['win'],
                "keystone": translateItemCodesToNames(runeIcons, str(participant['perks']['styles'][0]['selections'][0]['perk'])),
                "secondaryRune": translateItemCodesToNames(runeIcons, str(participant['perks']['styles'][1]['style'])),
                "runePage": buildRunePage(participant.get('perks')),
                "ban": bansByPuuid.get(puuid, ""),
            }
            
            history['matchData'].append(newEntry)
    
    except KeyError:
        pass
    
    if len(history['matchData']) > 1:
        gameData.append(history)

    insertDatabaseMatchHistory(gameData)
