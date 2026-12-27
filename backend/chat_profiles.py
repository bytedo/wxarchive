"""Identity and image assets from one fixed local chat-cache revision."""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import math
from collections import OrderedDict
from pathlib import Path
import sqlite3
import threading
import time
import warnings

from PIL import Image, UnidentifiedImageError

from sns_snapshot import check_cancel


MAX_IMAGE_BYTES = 5_000_000
MAX_IMAGE_DIMENSION = 4096
DISPLAY_IMAGE_DIMENSION = 256
SOURCE_STATES = {"available", "missing", "unavailable"}
AVATAR_CACHE_CAPACITY = 128
ASSET_CACHE_CAPACITY = 256


class ProfileError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _connect(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def _identity(value, *, allow_empty=False):
    if value is None and allow_empty:
        return None
    if not isinstance(value, str) or (not value and not allow_empty) or len(value) > 4096:
        raise ProfileError("invalid_identity", "人物来源身份无效。")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ProfileError("invalid_identity", "人物来源身份无效。") from None
    return value or None


def _label(username):
    return "用户 " + hashlib.md5(username.encode("utf-8")).hexdigest()[:4]


def _text(value):
    return value if isinstance(value, str) and value else None


def _raw_value(value):
    if isinstance(value, bytes):
        return {"encoding": "base64", "value": base64.b64encode(value).decode("ascii")}
    if isinstance(value, float) and not math.isfinite(value):
        return {"encoding": "float_text", "value": str(value)}
    return value


class ProfileStore:
    def __init__(self, contact_snapshot, avatar_snapshot, *, observed_at,
                 self_username=None, synthetic=False, source_status=None,
                 avatar_cache_capacity=AVATAR_CACHE_CAPACITY,
                 asset_cache_capacity=ASSET_CACHE_CAPACITY, cancel=None, detail_progress=None,
                 lazy_groups=False):
        if not isinstance(observed_at, str) or not observed_at:
            raise ProfileError("invalid_observed_at", "资料读取时间无效。")
        if not isinstance(synthetic, bool):
            raise ProfileError("invalid_synthetic", "资料来源标记无效。")
        if not isinstance(lazy_groups, bool):
            raise ProfileError("invalid_group_mode", "群聊资料读取方式无效。")
        self._lazy_groups = lazy_groups
        self._pending_groups = {}
        if source_status is not None and not isinstance(source_status, dict):
            raise ProfileError("invalid_source_status", "资料来源状态无效。")
        if not isinstance(avatar_cache_capacity, int) or isinstance(avatar_cache_capacity, bool) \
                or avatar_cache_capacity < 1:
            raise ProfileError("invalid_capacity", "头像缓存容量无效。")
        self.avatar_cache_capacity = avatar_cache_capacity
        if not isinstance(asset_cache_capacity, int) or isinstance(asset_cache_capacity, bool) \
                or asset_cache_capacity < 1:
            raise ProfileError("invalid_capacity", "图片缓存容量无效。")
        self.asset_cache_capacity = asset_cache_capacity
        self.observed_at = observed_at
        self._detail_progress = detail_progress
        self._last_progress = 0.0
        self.self_username = _identity(self_username, allow_empty=True)
        self.synthetic = synthetic
        self._lock = threading.RLock()
        self._paths = {"contact": Path(contact_snapshot) if contact_snapshot else None,
                       "head_image": Path(avatar_snapshot) if avatar_snapshot else None}
        self._sources = {}
        self._people = {}
        self._contact_ids = {}
        self._groups = {}
        self._group_status = "unavailable"
        self._avatars = OrderedDict()
        self._avatar_identity_count = 0
        self._evicted_avatar_identity_count = 0
        self._assets = OrderedDict()
        self._asset_image_count = 0
        self._evicted_asset_image_count = 0
        check_cancel(cancel)
        for source, path in self._paths.items():
            supplied = (source_status or {}).get(source)
            if isinstance(supplied, dict):
                state = supplied.get("status")
            else:
                state = supplied
            if state is not None and (not isinstance(state, str) or state not in SOURCE_STATES):
                raise ProfileError("invalid_source_status", "资料来源状态无效。")
            if state in {"missing", "unavailable"}:
                self._sources[source] = state
            else:
                self._sources[source] = "available" if path and path.is_file() else "missing"
                if state == "available" and self._sources[source] == "missing":
                    self._sources[source] = "unavailable"
        self._load_contacts(cancel)
        self._check_avatar_source()
        check_cancel(cancel)

    @property
    def names(self):
        with self._lock:
            return {username: person["remark"] or person["nickname"] or _label(username)
                    for username, person in self._people.items()}

    @property
    def sources(self):
        with self._lock:
            return {key: {"status": value, "observed_at": self.observed_at}
                    for key, value in self._sources.items()}

    def _load_contacts(self, cancel):
        if self._sources["contact"] != "available":
            self._group_status = self._sources["contact"]
            return
        connection = None
        try:
            connection = _connect(self._paths["contact"])
            if cancel is not None:
                connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
            total = connection.execute("SELECT COUNT(*) FROM contact WHERE username != ''").fetchone()[0]
            self._profile_progress("chat-people", "正在整理人物资料", 0, total, force=True)
            processed = 0
            for row in connection.execute(
                    "SELECT id, username, alias, remark, nick_name, delete_flag "
                    "FROM contact WHERE username != '' ORDER BY id"):
                check_cancel(cancel)
                processed += 1
                if processed % 128 == 0:
                    self._profile_progress("chat-people", "正在整理人物资料", processed, total)
                row_id, username, alias, remark, nickname, deleted = row
                if not isinstance(username, str) or not username or len(username) > 4096:
                    continue
                if username in self._people:
                    raise sqlite3.DatabaseError("duplicate identity")
                self._people[username] = {"nickname": _text(nickname), "remark": _text(remark),
                                          "alias": _text(alias), "deleted": bool(deleted)}
                self._contact_ids[row_id] = username
            self._profile_progress("chat-people", "人物资料已整理", processed, total, force=True)
            self._load_groups(connection, cancel)
        except (sqlite3.Error, OSError, ValueError):
            self._sources["contact"] = self._group_status = "unavailable"
            self._people.clear()
            self._contact_ids.clear()
            self._groups.clear()
            self._pending_groups.clear()
        finally:
            if connection is not None:
                connection.close()

    def _profile_progress(self, stage, detail, completed=0, total=None, *, force=False):
        if self._detail_progress is None:
            return
        now = time.monotonic()
        if force or now - self._last_progress >= 0.2:
            self._last_progress = now
            self._detail_progress({"phase": "profiles", "stage": stage, "detail": detail,
                                   "unit": "items", "completed": completed, "total": total})

    def _load_groups(self, connection, cancel):
        try:
            self._profile_progress("chat-groups", "正在整理群聊成员", force=True)
            rooms = {}
            for room_id, username, owner in connection.execute("SELECT id, username, owner FROM chat_room"):
                check_cancel(cancel)
                if not isinstance(username, str) or not username or len(username) > 4096:
                    continue
                if username in self._groups:
                    raise sqlite3.DatabaseError("duplicate group identity")
                group = {"owner_source_username": _text(owner), "member_source_usernames": [],
                         "unresolved_member_count": 0, "deleted_member_source_usernames": []}
                rooms[room_id] = group
                self._groups[username] = group
                if self._lazy_groups:
                    self._pending_groups[username] = room_id
            if self._lazy_groups:
                self._group_status = "available"
                self._profile_progress("chat-groups", "群聊目录已整理，成员资料按需读取", len(rooms), len(rooms), force=True)
                return
            seen = set()
            processed = 0
            for room_id, member_id in connection.execute("SELECT room_id, member_id FROM chatroom_member"):
                check_cancel(cancel)
                processed += 1
                if processed % 128 == 0:
                    self._profile_progress("chat-groups", "正在整理群聊成员", processed)
                if (room_id, member_id) in seen or room_id not in rooms:
                    continue
                seen.add((room_id, member_id))
                group = rooms[room_id]
                username = self._contact_ids.get(member_id)
                if username is None:
                    group["unresolved_member_count"] += 1
                else:
                    group["member_source_usernames"].append(username)
                    if self._people[username]["deleted"]:
                        group["deleted_member_source_usernames"].append(username)
            for group in self._groups.values():
                group["member_source_usernames"] = sorted(set(group["member_source_usernames"]))
                group["deleted_member_source_usernames"].sort()
            self._group_status = "available"
            self._profile_progress("chat-groups", "群聊成员已整理", processed, processed, force=True)
        except sqlite3.Error:
            self._groups.clear()
            self._pending_groups.clear()
            self._group_status = "unavailable"

    def _load_group_members(self, username, cancel=None):
        room_id = self._pending_groups.get(username)
        if room_id is None:
            return
        check_cancel(cancel)
        group = copy.deepcopy(self._groups[username])
        connection = None
        try:
            connection = _connect(self._paths["contact"])
            if cancel is not None:
                connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
            seen = set()
            for (member_id,) in connection.execute("SELECT member_id FROM chatroom_member WHERE room_id=?", (room_id,)):
                check_cancel(cancel)
                if member_id in seen:
                    continue
                seen.add(member_id)
                member = self._contact_ids.get(member_id)
                if member is None:
                    group["unresolved_member_count"] += 1
                else:
                    group["member_source_usernames"].append(member)
                    if self._people[member]["deleted"]:
                        group["deleted_member_source_usernames"].append(member)
            group["member_source_usernames"] = sorted(set(group["member_source_usernames"]))
            group["deleted_member_source_usernames"].sort()
            check_cancel(cancel)
            self._groups[username] = group
            self._pending_groups.pop(username, None)
        except sqlite3.Error:
            check_cancel(cancel)
            # An unavailable membership table does not discard readable names.
            self._groups.pop(username, None)
            self._pending_groups.pop(username, None)
            self._group_status = "unavailable"
        finally:
            if connection is not None:
                connection.close()

    def _check_avatar_source(self):
        if self._sources["head_image"] != "available":
            return
        connection = None
        try:
            connection = _connect(self._paths["head_image"])
            connection.execute("SELECT username, image_buffer, update_time FROM head_image LIMIT 0")
        except (sqlite3.Error, OSError, ValueError):
            self._sources["head_image"] = "unavailable"
        finally:
            if connection is not None:
                connection.close()

    def _avatar(self, username, cancel):
        check_cancel(cancel)
        if username in self._avatars:
            self._avatars.move_to_end(username)
            asset_id = self._avatars[username]["asset_id"]
            if asset_id in self._assets:
                self._assets.move_to_end(asset_id)
            return self._avatars[username]
        state = self._sources["head_image"]
        avatar = {"status": state if state != "available" else "missing", "asset_id": None,
                  "source": "local_head_image_cache", "observed_at": self.observed_at,
                  "historical": False, "reason": "source_missing" if state == "missing" else
                  ("source_unavailable" if state == "unavailable" else "not_cached"),
                  "source_update_time_raw": None, "source_update_time_unit": "unknown"}
        if state != "available":
            self._remember_avatar(username, avatar)
            return avatar
        connection = None
        try:
            connection = _connect(self._paths["head_image"])
            rows = connection.execute(
                "SELECT typeof(image_buffer), length(image_buffer), update_time FROM head_image "
                "WHERE username=? LIMIT 2", (username,)).fetchall()
            if len(rows) > 1:
                avatar.update(status="invalid", reason="ambiguous_identity")
            elif rows:
                storage, length, updated_at = rows[0]
                avatar["source_update_time_raw"] = _raw_value(updated_at)
                if storage != "blob":
                    avatar.update(status="invalid", reason="invalid_storage")
                elif not length:
                    avatar.update(status="invalid", reason="empty_image")
                elif length > MAX_IMAGE_BYTES:
                    avatar.update(status="invalid", reason="image_too_large")
                else:
                    check_cancel(cancel)
                    blob = connection.execute("SELECT image_buffer FROM head_image WHERE username=?",
                                              (username,)).fetchone()[0]
                    self._decode_avatar(username, blob, avatar, cancel)
        except (sqlite3.Error, OSError, ValueError):
            avatar.update(status="unavailable", reason="source_unavailable")
        finally:
            if connection is not None:
                connection.close()
        check_cancel(cancel)
        self._remember_avatar(username, avatar)
        return avatar

    def _remember_avatar(self, username, avatar):
        if username in self._avatars:
            self._avatars.move_to_end(username)
        else:
            self._avatar_identity_count += 1
            while len(self._avatars) >= self.avatar_cache_capacity:
                self._avatars.popitem(last=False)
                self._evicted_avatar_identity_count += 1
        self._avatars[username] = avatar

    def _remember_asset(self, asset_id, asset):
        if asset_id in self._assets:
            self._assets.move_to_end(asset_id)
        else:
            self._asset_image_count += 1
            while len(self._assets) >= self.asset_cache_capacity:
                self._assets.popitem(last=False)
                self._evicted_asset_image_count += 1
        self._assets[asset_id] = asset

    def _decode_avatar(self, username, blob, avatar, cancel):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(blob)) as original:
                    if not 0 < original.width <= MAX_IMAGE_DIMENSION or not 0 < original.height <= MAX_IMAGE_DIMENSION:
                        avatar.update(status="invalid", reason="dimensions_too_large")
                        return
                    source_width, source_height, source_format = original.width, original.height, original.format
                    original.load()
                    check_cancel(cancel)
                    alpha = "A" in original.getbands() or "transparency" in original.info
                    image = original.convert("RGBA" if alpha else "RGB")
                    image.thumbnail((DISPLAY_IMAGE_DIMENSION, DISPLAY_IMAGE_DIMENSION), Image.Resampling.LANCZOS)
                    output = io.BytesIO()
                    image.save(output, format="PNG")
                    encoded = output.getvalue()
                    width, height = image.size
            check_cancel(cancel)
            digest = hashlib.sha256(encoded).hexdigest()
            asset_id = "avatar-sha256:" + digest
            source = {"source_username": username, "sha256": hashlib.sha256(blob).hexdigest(),
                      "byte_length": len(blob), "width": source_width, "height": source_height,
                      "format": source_format, "source_update_time_raw": avatar["source_update_time_raw"],
                      "source_update_time_unit": "unknown"}
            if asset_id not in self._assets:
                asset = {
                    "id": asset_id, "mime_type": "image/png",
                    "data_uri": "data:image/png;base64," + base64.b64encode(encoded).decode("ascii"),
                    "sha256": digest, "width": width, "height": height, "byte_length": len(encoded),
                    "source": "local_head_image_cache", "observed_at": self.observed_at,
                    "historical": False, "synthetic": self.synthetic, "sources": [],
                    "transform": {"kind": "display_derivative", "format": "PNG",
                                  "maximum_dimension": DISPLAY_IMAGE_DIMENSION,
                                  "alpha": "preserved", "animation": "first_frame"}}
                self._remember_asset(asset_id, asset)
            else:
                self._assets.move_to_end(asset_id)
            sources = self._assets[asset_id]["sources"]
            if not any(entry["source_username"] == username for entry in sources):
                sources.append(source)
                del sources[:-self.avatar_cache_capacity]
            avatar.update(status="available", asset_id=asset_id, reason=None)
        except (UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning,
                OSError, ValueError, SyntaxError):
            avatar.update(status="invalid", reason="image_decode_failed")

    def profile(self, username, *, is_group_context=False, cancel=None, include_avatar=True):
        username = _identity(username)
        if not isinstance(is_group_context, bool):
            raise ProfileError("invalid_group_context", "会话类型无效。")
        if not isinstance(include_avatar, bool):
            raise ProfileError("invalid_avatar_mode", "头像读取方式无效。")
        check_cancel(cancel)
        with self._lock:
            row = self._people.get(username)
            source_state = self._sources["contact"]
            profile_status = ("deleted" if row["deleted"] else "available") if row else (
                "missing" if source_state == "available" else source_state)
            values = {key: row[key] if row else None for key in ("nickname", "remark", "alias")}
            status = {key: ("available" if value else "not_set") if row else profile_status
                      for key, value in values.items()}
            status["group_display_name"] = "not_parsed" if is_group_context else "not_applicable"
            status["is_self"] = "available" if self.self_username else "unknown"
            return {"source_username": username, "display_name": values["remark"] or values["nickname"] or _label(username),
                    **values, "is_self": username == self.self_username if self.self_username else None,
                    "group_display_name": None, "field_status": status,
                    "avatar": copy.deepcopy(self._avatar(username, cancel) if include_avatar or username in self._avatars else
                                            {"status": "pending" if self._sources["head_image"] == "available" else self._sources["head_image"],
                                             "asset_id": None, "reason": "on_demand", "source_update_time_raw": None}),
                    "profile_source": {"source": "local_contact_cache", "status": profile_status,
                                       "reason": None if row else ("not_recorded" if source_state == "available"
                                                                  else "source_" + source_state)},
                    "observed_at": self.observed_at, "historical": False, "synthetic": self.synthetic}

    def avatar_asset(self, username, *, cancel=None):
        username = _identity(username)
        with self._lock:
            avatar = self._avatar(username, cancel)
            asset = self._build_asset(username, avatar, cancel)
            if asset:
                asset["sources"] = [source for source in asset["sources"] if source["source_username"] == username]
            return asset

    def _build_asset(self, username, avatar, cancel):
        if avatar["status"] != "available" or not avatar["asset_id"]:
            return None
        asset = self._assets.get(avatar["asset_id"])
        if asset is None or not any(source["source_username"] == username for source in asset["sources"]):
            self._avatars.pop(username, None)
            avatar.update(self._avatar(username, cancel))
            asset = self._assets.get(avatar["asset_id"])
        if asset is not None:
            self._assets.move_to_end(avatar["asset_id"])
        return copy.deepcopy(asset)

    def _group(self, username, cancel=None):
        with self._lock:
            self._load_group_members(username, cancel)
            return self._group_info(username)

    def _group_info(self, username):
        group = copy.deepcopy(self._groups.get(username))
        if group is not None:
            owner = group["owner_source_username"]
            if owner is None:
                group["owner_identity_status"] = "missing"
            else:
                try:
                    _identity(owner)
                except ProfileError:
                    group["owner_source_username"] = None
                    group["owner_identity_status"] = "invalid"
                else:
                    group["owner_identity_status"] = "available"
        state = "available" if group else ("missing" if self._group_status == "available" else self._group_status)
        if group is None:
            group = {"owner_source_username": None, "member_source_usernames": None,
                     "deleted_member_source_usernames": None, "unresolved_member_count": None}
        members = group["member_source_usernames"]
        group.update(status=state, known_member_count=len(members) if members is not None else None,
                     completeness="unknown", historical=False, observed_at=self.observed_at,
                     source="local_contact_cache", group_display_names_status="not_parsed",
                     scope="local_member_relationships", synthetic=self.synthetic)
        return group

    def bundle(self, usernames, *, conversation_username, is_group, cancel=None):
        conversation_username = _identity(conversation_username)
        if not isinstance(is_group, bool) or isinstance(usernames, (str, bytes)):
            raise ProfileError("invalid_participants", "会话人物范围无效。")
        try:
            related = {_identity(username) for username in usernames if username is not None and username != ""}
        except TypeError:
            raise ProfileError("invalid_participants", "会话人物范围无效。") from None
        if self.self_username:
            related.add(self.self_username)
        if not is_group:
            related.add(conversation_username)
        else:
            related.discard(conversation_username)
        check_cancel(cancel)
        with self._lock:
            assets = {}

            def capture(username, *, group_context=False):
                person = self.profile(username, is_group_context=group_context, cancel=cancel)
                asset = self.avatar_asset(username, cancel=cancel)
                if asset:
                    target = assets.setdefault(asset["id"], asset)
                    recorded = {source["source_username"] for source in target["sources"]}
                    target["sources"].extend(source for source in asset["sources"]
                                             if source["source_username"] not in recorded)
                return person

            participants = [capture(username, group_context=is_group) for username in sorted(related)]
            conversation_profile = capture(conversation_username)
            conversation_profile.update(is_group=is_group, group=self._group(conversation_username, cancel) if is_group else None,
                                        participants_scope="record_senders_and_account" if is_group else
                                        "record_senders_account_and_peer")
            account_profile = capture(self.self_username) if self.self_username else None
            check_cancel(cancel)
            return {"participants": participants, "assets": assets, "conversation_profile": conversation_profile,
                    "account_profile": account_profile, "sources": self.sources,
                    "observed_at": self.observed_at, "synthetic": self.synthetic,
                    "avatar_cache": {"capacity": self.avatar_cache_capacity,
                                     "asset_capacity": self.asset_cache_capacity,
                                     "identity_count": self._avatar_identity_count,
                                     "evicted_identity_count": self._evicted_avatar_identity_count,
                                     "asset_image_count": self._asset_image_count,
                                     "evicted_asset_image_count": self._evicted_asset_image_count}}

    def stats(self, usernames, *, cancel=None):
        if isinstance(usernames, (str, bytes)):
            raise ProfileError("invalid_participants", "会话人物范围无效。")
        try:
            identities = sorted({_identity(username) for username in usernames if username is not None and username != ""})
        except TypeError:
            raise ProfileError("invalid_participants", "会话人物范围无效。") from None
        avatars = {state: 0 for state in ("available", "missing", "unavailable", "invalid")}
        profiles = {state: 0 for state in ("available", "missing", "unavailable", "deleted")}
        for username in identities:
            check_cancel(cancel)
            person = self.profile(username, cancel=cancel)
            avatars[person["avatar"]["status"]] += 1
            profiles[person["profile_source"]["status"]] += 1
        return {"identities": len(identities), "avatars": avatars, "profiles": profiles,
                "observed_at": self.observed_at, "synthetic": self.synthetic}
