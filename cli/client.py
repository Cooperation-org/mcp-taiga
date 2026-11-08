"""Thin wrapper around TaigaAPI for config loading and common lookups."""

import os
import re
from pathlib import Path
from taiga import TaigaAPI
from taiga.requestmaker import RequestMaker


def load_config():
    """Load config from ~/.mcp-taiga.conf or env vars."""
    config = {
        'TAIGA_URL': 'https://taiga.linkedtrust.us',
        'TAIGA_TOKEN': None,
        # Long-lived Taiga application token (external_apps_applicationtoken).
        # When set, no login, no expiry: sent as "Authorization: Application <token>".
        'TAIGA_APP_TOKEN': None,
        'TAIGA_REFRESH': None,
        'TAIGA_USERNAME': None,
        'TAIGA_PASSWORD': None,
        'TAG_TEAM': 'cook',
        'TAG_CASH': 'usd',
        'DEFAULT_PROJECT': None,
    }

    # Read conf file
    conf_path = Path(os.environ.get('MCP_TAIGA_CONF') or Path.home() / '.mcp-taiga.conf')
    if conf_path.exists():
        for line in conf_path.read_text().splitlines():
            line = line.strip()
            if '=' in line and not line.startswith('#'):
                key, val = line.split('=', 1)
                config[key.strip()] = val.strip()

    # Env vars override
    for key in config:
        env_val = os.environ.get(key)
        if env_val:
            config[key] = env_val

    return config


def get_default_project():
    """Return default project slug from config, or error."""
    config = load_config()
    proj = config.get('DEFAULT_PROJECT')
    if not proj:
        raise SystemExit(
            "No project specified and no DEFAULT_PROJECT configured.\n"
            "Set DEFAULT_PROJECT in ~/.mcp-taiga.conf or pass project as argument."
        )
    return proj


def _jwt_expired(token, skew=60):
    """True if a JWT access token is expired (or expires within `skew` seconds).

    Non-JWT or undecodable tokens are treated as NOT expired (best-effort use).
    """
    import base64
    import json
    import time
    try:
        payload = token.split('.')[1]
        payload += '=' * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return False
    exp = claims.get('exp')
    if not exp:
        return False
    return time.time() >= (exp - skew)


def login_for_tokens(host, username, password):
    """Authenticate username/password against Taiga.

    Returns (auth_token, refresh_token); refresh_token is None if the server
    doesn't issue one."""
    import requests
    resp = requests.post(
        f'{host}/api/v1/auth',
        json={'type': 'normal', 'username': username, 'password': password},
        timeout=15,
    )
    if not resp.ok:
        raise SystemExit(
            f"Taiga login failed for '{username}' ({resp.status_code}). "
            f"Check TAIGA_USERNAME/TAIGA_PASSWORD."
        )
    data = resp.json()
    return data['auth_token'], data.get('refresh')


def login_for_token(host, username, password):
    """Back-compat wrapper: return only the access token."""
    return login_for_tokens(host, username, password)[0]


def refresh_access_token(host, refresh):
    """Exchange a refresh token for a new (auth_token, refresh) pair without a
    password. Returns (None, None) when the refresh token is missing, invalid,
    or expired, so callers can fall back to a full login."""
    if not refresh:
        return None, None
    import requests
    try:
        resp = requests.post(
            f'{host}/api/v1/auth/refresh',
            json={'refresh': refresh},
            timeout=15,
        )
    except requests.RequestException:
        return None, None
    if not resp.ok:
        return None, None
    data = resp.json()
    # Taiga rotates the refresh token on each use; keep the new one if present.
    return data.get('auth_token'), data.get('refresh', refresh)


def _cache_tokens(token, refresh=None):
    """Persist freshly-minted tokens back to ~/.mcp-taiga.conf when that file
    exists, so subsequent invocations reuse them. Env-only credential setups
    (no conf file) simply re-authenticate each run. Best-effort: never blocks a
    working token."""
    conf_path = Path.home() / '.mcp-taiga.conf'
    if not conf_path.exists():
        return
    updates = {'TAIGA_TOKEN': token}
    if refresh:
        updates['TAIGA_REFRESH'] = refresh
    try:
        lines = conf_path.read_text().splitlines()
        out, seen = [], set()
        for line in lines:
            key = line.split('=', 1)[0].strip() if '=' in line else None
            if key in updates:
                out.append(f'{key}={updates[key]}')
                seen.add(key)
            else:
                out.append(line)
        for key, val in updates.items():
            if key not in seen:
                out.append(f'{key}={val}')
        conf_path.write_text('\n'.join(out) + '\n')
        conf_path.chmod(0o600)
    except Exception:
        pass  # caching is best-effort; never block a working token


def _cache_token(token):
    """Back-compat wrapper for callers that only have an access token."""
    _cache_tokens(token)


def resolve_token(config):
    """Return a usable Taiga token. Preference order:

    1. The cached access token, if still valid.
    2. A new access token minted from the cached refresh token (no password) —
       this is what spares the user from re-logging in every day.
    3. A fresh login from configured TAIGA_USERNAME/TAIGA_PASSWORD.
    4. The (expired) cached token as a last resort, letting the API try anyway.
    """
    token = config.get('TAIGA_TOKEN')
    refresh = config.get('TAIGA_REFRESH')
    username = config.get('TAIGA_USERNAME')
    password = config.get('TAIGA_PASSWORD')

    if token and not _jwt_expired(token):
        return token

    # Renew silently with the refresh token before asking for a password.
    new_token, new_refresh = refresh_access_token(config['TAIGA_URL'], refresh)
    if new_token:
        _cache_tokens(new_token, new_refresh)
        config['TAIGA_REFRESH'] = new_refresh
        return new_token

    if username and password:
        new_token, new_refresh = login_for_tokens(
            config['TAIGA_URL'], username, password)
        _cache_tokens(new_token, new_refresh)
        return new_token

    if token:
        return token  # expired but nothing to refresh with; let the API try anyway

    raise SystemExit(
        "No Taiga credentials configured.\n"
        "Run: mcp-taiga login, or set TAIGA_USERNAME and TAIGA_PASSWORD."
    )


def get_api():
    """Return authenticated TaigaAPI instance."""
    config = load_config()
    if config.get('TAIGA_APP_TOKEN'):
        token, token_type = config['TAIGA_APP_TOKEN'], 'Application'
    else:
        token, token_type = resolve_token(config), 'Bearer'
    api = TaigaAPI(host=config['TAIGA_URL'])
    api.token = token
    api.token_type = token_type
    api.raw_request = RequestMaker(
        '/api/v1', config['TAIGA_URL'], token, token_type,
        api.tls_verify, proxies=api.proxies,
    )
    api._init_resources()
    return api


# Cache for project lookups
_project_cache = {}


def get_project(api, slug):
    """Get project by slug, with caching."""
    if slug not in _project_cache:
        projects = api.projects.list()
        for p in projects:
            _project_cache[p.slug] = p
        if slug not in _project_cache:
            # Try partial match
            for p_slug, p in _project_cache.items():
                if slug in p_slug:
                    _project_cache[slug] = p
                    break
    if slug not in _project_cache:
        raise SystemExit(f"Project '{slug}' not found. Run: mcp-taiga projects")
    return _project_cache[slug]


def get_project_users(api, project):
    """Fetch the user objects for everyone on a project.

    /api/v1/memberships carries no `username` — only the user id, full_name
    and email. /api/v1/users?project=<id> is the endpoint that carries it.
    """
    import requests
    users = []
    page = 1
    while True:
        resp = requests.get(
            f'{api.host}/api/v1/users?project={project.id}&page={page}',
            headers={'Authorization': f'{api.token_type} {api.token}'},
        )
        if not resp.ok:
            break
        batch = resp.json()
        if not batch:
            break
        users.extend(batch)
        if not resp.headers.get('x-pagination-next'):
            break
        page += 1
    return users


def get_memberships(api, project):
    """Fetch project memberships via REST API (works with Taiga 6+).

    Taiga's membership serializer has no `username` field, so every caller
    that wanted one got an empty string. Join each membership to its user
    object by id and fill `username` in.
    """
    import requests
    resp = requests.get(
        f'{api.host}/api/v1/memberships?project={project.id}',
        headers={'Authorization': f'{api.token_type} {api.token}'},
    )
    resp.raise_for_status()
    memberships = resp.json()

    try:
        usernames = {
            u['id']: u.get('username', '')
            for u in get_project_users(api, project)
            if u.get('id') is not None
        }
    except Exception:
        # A membership list without usernames is still useful (ids, names,
        # roles); don't fail the whole command on the enrichment call.
        return memberships

    for m in memberships:
        if not m.get('username'):
            m['username'] = usernames.get(m.get('user'), '')
    return memberships


def get_all_users(api):
    """Fetch every Taiga user (paginated)."""
    import requests
    users = []
    page = 1
    while True:
        resp = requests.get(
            f'{api.host}/api/v1/users?page={page}',
            headers={'Authorization': f'{api.token_type} {api.token}'},
        )
        if not resp.ok:
            break
        batch = resp.json()
        if not batch:
            break
        users.extend(batch)
        if not resp.headers.get('x-pagination-next'):
            break
        page += 1
    return users


def get_roles(api, project):
    """Fetch the roles defined on a project."""
    import requests
    resp = requests.get(
        f'{api.host}/api/v1/roles?project={project.id}',
        headers={'Authorization': f'{api.token_type} {api.token}'},
    )
    resp.raise_for_status()
    return resp.json()


def resolve_role(api, project, role_name):
    """Resolve a role name (case-insensitive, partial) to a role dict.

    With no name, default to 'Stakeholder' if the project has it, else the
    first role. Returns the full role dict so callers can show the name used.
    """
    roles = get_roles(api, project)
    if not roles:
        raise SystemExit(f"Project '{project.slug}' has no roles defined.")
    if role_name:
        nl = role_name.lower()
        for r in roles:
            if r['name'].lower() == nl:
                return r
        for r in roles:
            if nl in r['name'].lower():
                return r
        avail = ', '.join(r['name'] for r in roles)
        raise SystemExit(f"Role '{role_name}' not found. Available: {avail}")
    for r in roles:
        if r['name'].lower() == 'stakeholder':
            return r
    return roles[0]


def resolve_taiga_user(api, ident, users=None):
    """Resolve an identifier (username, email, full name, or numeric id) to a
    full Taiga user dict. Raises SystemExit with candidates when the match is
    ambiguous or absent."""
    if users is None:
        users = get_all_users(api)
    il = str(ident).strip().lower()
    # Exact username / email / id first
    for u in users:
        if (il == (u.get('username') or '').lower()
                or il == (u.get('email') or '').lower()
                or il == str(u.get('id'))):
            return u
    # Fall back to full-name / substring match
    matches = [
        u for u in users
        if il in (u.get('full_name') or '').lower()
        or il in (u.get('username') or '').lower()
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SystemExit(f"No Taiga user matches '{ident}'.")
    listed = ', '.join(f"{u['username']} ({u.get('full_name') or '?'})" for u in matches[:10])
    raise SystemExit(
        f"'{ident}' is ambiguous. Candidates: {listed}. "
        f"Use an exact username."
    )


def add_membership(api, project, role_id, username, is_admin=False):
    """Create a project membership. Returns the requests.Response so the caller
    can distinguish created (201), already-a-member, and other errors.

    NOTE: this Taiga sends an invitation email AFTER creating the row, and its
    mail backend is unconfigured, so a successful create still returns 500. The
    membership IS created; callers must verify by re-reading, not by status."""
    import requests
    return requests.post(
        f'{api.host}/api/v1/memberships',
        headers={
            'Authorization': f'{api.token_type} {api.token}',
            'Content-Type': 'application/json',
        },
        json={'project': project.id, 'role': role_id,
              'username': username, 'is_admin': is_admin},
    )


def set_membership(api, membership_id, **fields):
    """PATCH an existing membership (e.g. is_admin=True, role=<id>). Returns the
    requests.Response. Unlike create, PATCH does not trigger the invite email,
    so its status is trustworthy."""
    import requests
    return requests.patch(
        f'{api.host}/api/v1/memberships/{membership_id}',
        headers={
            'Authorization': f'{api.token_type} {api.token}',
            'Content-Type': 'application/json',
        },
        json=fields,
    )


def admin_role(api, project, prefer=None):
    """Return a role dict on PROJECT that carries full edit permissions (can
    modify user stories and tasks). Used as the default 'admin' role so an
    onboarded member can actually change assignees. Prefers a role named
    `prefer`, then 'Product Owner', then any full-permission role."""
    roles = get_roles(api, project)
    full = [r for r in roles
            if 'modify_us' in r['permissions'] and 'modify_task' in r['permissions']]
    if not full:
        return None
    if prefer:
        pl = prefer.lower()
        for r in full:
            if r['name'].lower() == pl:
                return r
    for r in full:
        if r['name'].lower() == 'product owner':
            return r
    return full[0]


def resolve_user(project, name, api=None):
    """Resolve a username/name fragment to a member user ID."""
    if api is None:
        api = get_api()
    name_lower = name.lower()
    memberships = get_memberships(api, project)
    for m in memberships:
        uid = m.get('user')
        uname = (m.get('username') or '').lower()
        fname = (m.get('full_name') or '').lower()
        email = (m.get('email') or '').lower()
        if (name_lower == uname or
                name_lower in fname or
                name_lower == email or
                name_lower == str(uid)):
            return uid
    names = [m.get('full_name') or m.get('email') or str(m.get('user')) for m in memberships]
    raise SystemExit(
        f"Member '{name}' not found in project. "
        f"Members: {', '.join(names)}"
    )


def get_status_id(project, status_name):
    """Resolve a user story status name to its ID (case-insensitive, partial match)."""
    import requests
    api = get_api()
    resp = requests.get(
        f'{api.host}/api/v1/userstory-statuses?project={project.id}',
        headers={'Authorization': f'{api.token_type} {api.token}'},
    )
    resp.raise_for_status()
    statuses = resp.json()
    name_lower = status_name.lower()
    # Exact match first
    for s in statuses:
        if s['name'].lower() == name_lower or s.get('slug', '').lower() == name_lower:
            return s['id']
    # Partial match
    for s in statuses:
        if name_lower in s['name'].lower():
            return s['id']
    available = ', '.join(s['name'] for s in statuses)
    raise SystemExit(f"Status '{status_name}' not found. Available: {available}")


def get_tag_labels():
    """Return (team_label, cash_label) from config."""
    config = load_config()
    return config['TAG_TEAM'], config['TAG_CASH']


def parse_due_date(value):
    """Validate a due date string and return it in Taiga's YYYY-MM-DD format.

    Accepts an ISO date (YYYY-MM-DD). Raises SystemExit with a clear message
    on a malformed date so the CLI fails loudly instead of silently dropping it.
    """
    from datetime import datetime
    try:
        return datetime.strptime(value.strip(), '%Y-%m-%d').strftime('%Y-%m-%d')
    except (ValueError, AttributeError):
        raise SystemExit(
            f"Invalid due date '{value}'. Use YYYY-MM-DD (e.g. 2026-06-14)."
        )


def build_tags(existing_tags, team=None, cash=None, extra_tags=None):
    """Build tag list, replacing any existing team/cash tags."""
    team_label, cash_label = get_tag_labels()
    team_re = re.compile(rf'\d+\s*{re.escape(team_label)}', re.I)
    cash_re = re.compile(rf'\d+\s*{re.escape(cash_label)}', re.I)

    tags = []
    if existing_tags:
        for t in existing_tags:
            tag_name = t[0] if isinstance(t, (list, tuple)) else t
            if team is not None and team_re.match(tag_name):
                continue
            if cash is not None and cash_re.match(tag_name):
                continue
            tags.append(tag_name)

    if team is not None and team > 0:
        tags.append(f'{team}{team_label}')
    if cash is not None and cash > 0:
        tags.append(f'{cash}{cash_label}')
    if extra_tags:
        tags.extend(extra_tags)
    return tags


def parse_earnings(tags):
    """Parse team and cash amounts from a tag list. Returns (team, cash)."""
    team_label, cash_label = get_tag_labels()
    team_re = re.compile(rf'(\d+)\s*{re.escape(team_label)}', re.I)
    cash_re = re.compile(rf'(\d+)\s*{re.escape(cash_label)}', re.I)

    team_total = 0
    cash_total = 0
    if not tags:
        return team_total, cash_total
    for t in tags:
        tag_name = t[0] if isinstance(t, (list, tuple)) else t
        m = team_re.search(tag_name)
        if m:
            team_total += int(m.group(1))
        m = cash_re.search(tag_name)
        if m:
            cash_total += int(m.group(1))
    return team_total, cash_total
