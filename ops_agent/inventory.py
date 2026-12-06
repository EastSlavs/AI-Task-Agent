"""Load locally managed server credentials and resolve authorised targets."""
from dataclasses import dataclass, field
from pathlib import Path
import json
import os
import re


class InventoryError(ValueError):
    pass


@dataclass(frozen=True)
class Server:
    id: str
    name: str
    host: str
    port: int
    username: str
    os: str
    password: str = field(default="", repr=False)
    key_file: str = field(default="", repr=False)
    passphrase: str = field(default="", repr=False)

    def public(self):
        return {"id": self.id, "name": self.name, "host": self.host,
                "port": self.port, "os": self.os}

    def identity(self):
        # This identity is stored locally for safe task resume. Only public()
        # is included in model prompts.
        return {**self.public(), "username": self.username}


def load_inventory(path):
    path = Path(path).expanduser().resolve()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise InventoryError("无法读取服务器配置，请确认它是 UTF-8 JSON 文本。") from exc
    rows = data.get("servers") if isinstance(data, dict) else data
    if not isinstance(rows, list) or not rows:
        raise InventoryError("服务器配置需要一个非空 servers 列表。")
    servers = {}
    for number, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise InventoryError(f"第 {number} 条服务器配置格式不正确。")
        server_id = row.get("id") or f"server-{number}"
        host = row.get("host") or row.get("ip")
        username = row.get("username") or row.get("user")
        port = row.get("port", 22)
        name = row.get("name") or row.get("alias") or server_id
        os_type = row.get("os", "auto")
        if (not isinstance(server_id, str) or
                not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", server_id) or server_id == "local"):
            raise InventoryError(f"第 {number} 条的 id 须为唯一英文标识，不能使用 local。")
        if server_id in servers:
            raise InventoryError(f"服务器 ID 重复：{server_id}")
        if not isinstance(host, str) or not host or len(host)>255 or re.search(r"\s|[\x00]", host):
            raise InventoryError(f"{server_id} 缺少有效 host/IP。")
        if not isinstance(username, str) or not username.strip() or re.search(r"[\r\n\x00]",username):
            raise InventoryError(f"{server_id} 缺少登录用户名。")
        if type(port) is not int or not 1 <= port <= 65535:
            raise InventoryError(f"{server_id} 的端口无效。")
        if not isinstance(name,str) or not name.strip():
            raise InventoryError(f"{server_id} 的名称无效。")
        if not isinstance(os_type,str) or os_type.lower() not in ("auto","linux","windows"):
            raise InventoryError(f"{server_id} 的 os 应为 auto、linux 或 windows。")
        password = row.get("password") or ""
        key_file = row.get("key_file") or row.get("private_key") or ""
        passphrase = row.get("passphrase") or ""
        if not all(isinstance(value,str) for value in (password,key_file,passphrase)):
            raise InventoryError(f"{server_id} 的密码及密钥字段须为字符串。")
        if not password and not key_file:
            raise InventoryError(f"{server_id} 须配置 password 或 key_file。")
        if key_file:
            key_path = Path(os.path.expandvars(key_file)).expanduser()
            if not key_path.is_absolute():
                key_path = path.parent / key_path
            key_file = str(key_path.resolve())
        servers[server_id] = Server(server_id,name,host,port,username,os_type.lower(),
                                    password,key_file,passphrase)
    return servers


def resolve_targets(task, selected, servers):
    """Explicit selection wins; otherwise resolve a mentioned IP/name/ID."""
    if selected:
        if any(server_id not in servers for server_id in selected):
            raise InventoryError("所选服务器已不在当前配置中。")
        return [servers[server_id] for server_id in dict.fromkeys(selected)]
    if not servers:
        raise InventoryError("请先导入服务器配置文件。")
    text = task.casefold()

    def mentioned(value):
        value = value.casefold()
        if not value:
            return False
        if value.isascii():
            return bool(re.search(r"(?<![A-Za-z0-9_.:-])"+re.escape(value)+
                                  r"(?![A-Za-z0-9_.:-])",text))
        return value in text

    matched = [s for s in servers.values() if any(mentioned(v) for v in (s.id,s.name,s.host))]
    if not matched and len(servers)==1:
        matched = list(servers.values())
    if not matched:
        raise InventoryError("任务未明确指定服务器，请在左侧选择要操作的一台或多台服务器。")
    if len({(s.host,s.port) for s in matched}) != len(matched):
        raise InventoryError("同一地址有多个登录配置，请明确选择要使用的账号。")
    return matched


class Redactor:
    """Keep configured passwords, private key paths and API tokens local."""
    def __init__(self, secrets=()):
        self.secrets = sorted({s for s in secrets if isinstance(s,str) and s},key=len,reverse=True)

    def text(self, value):
        value = str(value)
        for secret in self.secrets:
            if len(secret)>=4:
                value = value.replace(secret,"[已隐藏凭据]")
            else:
                value = re.sub(r"(?<!\w)"+re.escape(secret)+r"(?!\w)","[已隐藏凭据]",value)
        value = re.sub(r"-----BEGIN [^\r\n]*PRIVATE KEY-----.*?-----END [^\r\n]*PRIVATE KEY-----",
                       "[已隐藏私钥]", value, flags=re.S)
        value = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+","Bearer [已隐藏凭据]",value)
        return value

    def data(self, value):
        if isinstance(value,str):
            return self.text(value)
        if isinstance(value,list):
            return [self.data(item) for item in value]
        if isinstance(value,dict):
            return {key:self.data(item) for key,item in value.items()}
        return value

    @classmethod
    def for_servers(cls, api_key, servers):
        return cls([api_key]+[value for server in servers for value in
                             (server.password,server.passphrase,server.key_file)])

