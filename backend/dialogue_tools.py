"""Fixed model-visible contracts. Approval and action identity belong to the host."""
from copy import deepcopy


def _schema(properties=None, required=()):
    return {"type": "object", "properties": properties or {},
            "required": list(required), "additionalProperties": False}


_ID = {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,128}$"}
_TEXT = {"type": "string", "maxLength": 2000}
_POST = _schema({"post_id": _ID}, ("post_id",))


def _entry(description, parameters, risk="readonly", permission="read", resource_id="", **extra):
    return {"description": description, "parameters": parameters, "risk": risk, "readonly": risk == "readonly",
            "permission": permission, "resource_id": resource_id, **extra}


TOOL_CATALOG = {
    "set_delivery_goal": _entry("Register the requested per-column counts and delivery stage from the latest user message. Does not grant permissions or enable disabled capabilities. Preserve an existing goal on continuation; never replace it with a smaller target to claim success.",
        _schema({'targets': {'type': 'object', 'properties': {name: {'type': 'integer', 'minimum': 1, 'maximum': 30}
            for name in ('daily_news', 'daily_wow', 'ai_digest', 'ai_wool', 'global_map', 'ai_digest_v2', 'daily_news_v2')},
            'minProperties': 1, 'additionalProperties': False}, 'save': {'type': 'boolean'}}, ('targets', 'save'))),
    "capabilities": _entry("List exact callable tool names and schemas; internal policy IDs are not callable MCP names.", _schema()),
    "list_capabilities": _entry("List exact callable tools and separately registered MCP tool IDs; never enables them.", _schema()),
    "sync_account": _entry("Read published posts and metrics from the configured dedicated profile, refresh local account preferences and knowledge. Never changes public platform content.",
        _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 1000}}),
        "platform_read", "platform_read", "builtin:account.sync"),
    "news_search": _entry("Collect dated news materials. Returns material IDs, sources and dates; no writing.",
        _schema({"query": _TEXT, "limit": {"type": "integer", "minimum": 1, "maximum": 30},
                 "days": {"type": "integer", "minimum": 1, "maximum": 7}}, ("query",)),
        resource_id="builtin:news.search"),
    "list_materials": _entry("Read retained dated materials from this conversation without network collection. Use before news_search on continuation. Query ranks existing materials; it is not a hard relevance filter.",
        _schema({"query": _TEXT, "limit": {"type": "integer", "minimum": 1, "maximum": 30},
                 "offset": {"type": "integer", "minimum": 0}}), resource_id="builtin:artifacts.read"),
    "generate_news": _entry("Fetch and verify the selected material's original article, then write exactly one daily_news or daily_wow draft without images. A search result with no body can be selected: this tool checks its source before writing and rejects insufficient evidence. Failure does not select another material.",
        _schema({"material_id": _ID, "column": {"enum": ["daily_news", "daily_wow"]},
                 "instructions": _TEXT}, ("material_id", "column")), "generation", "generate",
        resource_ids={"daily_news": "builtin:news.generate", "daily_wow": "builtin:wow.generate"}),
    "generate_digest": _entry("Produce one illustrated issue. 每日新闻v2=daily_news_v2 (10 stories in ONE draft); 每日AI讯息v2=ai_digest_v2 (offers, releases and papers). Without v2 keep ai_digest, ai_wool or global_map.",
        _schema({"column": {"enum": ["ai_digest", "ai_wool", "global_map", "daily_news_v2", "ai_digest_v2"]}, "instructions": _TEXT}, ("column",)),
        "generation", "generate", resource_ids={"ai_digest": "builtin:ai.generate", "ai_wool": "builtin:wool.generate", "global_map": "builtin:global_map.generate",
                                                "ai_digest_v2": "builtin:ai.generate", "daily_news_v2": "builtin:news.generate"}),
    "create_image": _entry("Create images for one owned draft using configured models and reference-image policy; no provider override.",
        _POST, "generation", "generate", "builtin:image.generate"),
    "inspect_draft": _entry("Read one conversation-owned draft and its retained receipts.", _POST, resource_id="builtin:artifacts.read"),
    "list_drafts": _entry("List only this conversation's current Beijing-date batch and verified draft receipts. "
        "Set include_history to see older drafts separately; they never count as today's output.",
        _schema({"include_history": {"type": "boolean"}}), resource_id="builtin:artifacts.read"),
    "inspect_delivery": _entry("Read the host delivery slots, current draft fingerprints and failure action IDs. Use these values for replace_local_draft; history does not consume delivery capacity. No platform access.", _schema()),
    "review_draft": _entry("Validate one owned draft without repair, generation or upload.", _POST, resource_id="builtin:content.review"),
    "revise_draft": _entry("Revise an unpublished, unsaved owned draft against its inspected revision fingerprint. For daily_news/daily_wow, pass updated title and/or body. For ai_digest, URL-bound items patch only matching entries; to drop unsupported entries explicitly pass retain_urls (nonempty subset of existing source URLs). Omit items to regenerate copy from retained sources. AI body/cards are derived together, not from the body argument. Retains an audit revision and original source evidence; never adds sources or uploads. Re-review afterwards.",
        _schema({'post_id': _ID, 'expected_revision': {'type': 'string', 'pattern': '^[a-f0-9]{64}$'},
                 'title': {'type': 'string', 'minLength': 1, 'maxLength': 20},
                 'body': {'type': 'string', 'minLength': 1, 'maxLength': 1000},
                 'instructions': _TEXT,
                 'retain_urls': {'type': 'array', 'minItems': 1, 'maxItems': 20, 'uniqueItems': True,
                                 'items': {'type': 'string', 'minLength': 1, 'maxLength': 1000}},
                 'items': {'type': 'array', 'minItems': 1, 'maxItems': 20, 'items': _schema({
                     'url': {'type': 'string', 'minLength': 1, 'maxLength': 1000},
                     'title': {'type': 'string', 'minLength': 1, 'maxLength': 120},
                     'summary': {'type': 'string', 'minLength': 1, 'maxLength': 400},
                 }, ('url', 'title', 'summary'))}}, ('post_id', 'expected_revision')),
        'generation', 'generate', '',
        resource_ids={'daily_news': 'builtin:news.generate', 'daily_wow': 'builtin:wow.generate', 'ai_digest': 'builtin:ai.generate'}),
    "replace_local_draft": _entry("Retire one failed or unqualified LOCAL draft (news or ai_digest) from its delivery slot without deleting files or platform drafts. Inspect the slot/revision first. Preserves consumed attempts and target counts; next generate_news or generate_digest fills the same empty slot. Never replace a confirmed or uncertain platform write. Accepts failed local actions, review_draft(passed=false), unqualified fallback, or explicit user replacement instruction.",
        _schema({'post_id': _ID, 'expected_revision': {'type': 'string', 'pattern': '^[a-f0-9]{64}$'},
                 'expected_slot_version': {'type': 'integer', 'minimum': 1},
                 'evidence_action_id': _ID}, ('post_id', 'expected_revision', 'expected_slot_version', 'evidence_action_id')),
        'generation', 'generate', '',
        resource_ids={'daily_news': 'builtin:news.generate', 'daily_wow': 'builtin:wow.generate',
                      'daily_news_v2': 'builtin:news.generate', 'ai_digest_v2': 'builtin:ai.generate',
                      'ai_digest': 'builtin:ai.generate', 'ai_wool': 'builtin:wool.generate',
                      'global_map': 'builtin:global_map.generate'}),
    "reconcile_draft": _entry("Read the configured platform draft and verify exact title/body/image count without saving, editing or publishing. Repairs a local receipt only on positive evidence; absence or ambiguity never permits upload retry.",
        _POST, 'platform_read', 'platform_read', 'builtin:xhs.drafts.read'),
    "save_draft": _entry("Save one reviewed owned draft to the configured dedicated profile, serially. Draft only; requires verified receipt.",
        _POST, "platform_write", "save_draft", "builtin:xhs.drafts.save_batch"),
    "knowledge_search": _entry("Search existing RAG in the host namespace for the specified purpose; no indexing or installation.",
        _schema({"query": _TEXT, "purpose": {"enum": ["evidence", "duplicate_reference", "style_reference", "operations"]},
                 "limit": {"type": "integer", "minimum": 1, "maximum": 30}}, ("query",))),
    "list_skills": _entry("List registered skills and enabled state, without executing scripts.", _schema()),
    "read_skill": _entry("Read an enabled registered skill body, or a registered resource by ID, never an arbitrary file path.",
        _schema({"skill_id": _ID, "resource_id": {"type": "string", "maxLength": 256}}, ("skill_id",))),
    "mcp_call": _entry("Call only an exact tool_id from capabilities.mcp_tools. Never prefix builtin policy IDs with mcp:. News generation uses generate_news/generate_digest directly.",
        _schema({"tool_id": {"type": "string", "pattern": "^mcp:(?!builtin:)[A-Za-z0-9_-]+:[A-Za-z0-9_.-]+$"},
                 "arguments": {"type": "object"}}, ("tool_id", "arguments")), permission="mcp_read"),
}


def tool_schemas():
    """OpenAI function format also accepted by LangChain convert_to_openai_tool."""
    return [{"type": "function", "function": {"name": name, "description": row["description"],
            "parameters": deepcopy(row["parameters"])}} for name, row in TOOL_CATALOG.items()]


def resource_id(name, arguments):
    row = TOOL_CATALOG[name]
    return row.get("resource_ids", {}).get(arguments.get("column"), row["resource_id"]) or (
        arguments.get("tool_id", "") if name == "mcp_call" else "")


def capability_view(resources):
    """Describe this loop's executable interface, not the legacy policy catalog."""
    rows = {row['id']: row for row in resources}
    mcps = [{key: row.get(key) for key in ('id', 'name', 'description', 'enabled', 'revoked_at', 'input_schema', 'health')}
            for row in resources if row.get('kind') == 'mcp']
    tools = []
    for name, spec in TOOL_CATALOG.items():
        refs = spec.get('resource_ids') or ({'': spec['resource_id']} if spec['resource_id'] else {})
        policies = []
        for column, identity in refs.items():
            row = rows.get(identity, {})
            policies.append({'column': column, 'resource_id': identity,
                'enabled': bool(row.get('enabled')) and not bool(row.get('revoked_at')),
                'revoked_at': row.get('revoked_at'), 'health': row.get('health', {'status': 'not_registered'})})
        enabled = any(row['enabled'] for row in policies) if policies else True
        if name == 'mcp_call':
            enabled = any(row.get('enabled') and not row.get('revoked_at') for row in mcps)
        tools.append({'name': name, 'description': spec['description'], 'input_schema': deepcopy(spec['parameters']),
            'enabled': enabled, 'permission': spec['permission'], 'policies': policies})
    return {'tools': tools, 'count': len(tools), 'mcp_tools': mcps,
        'usage': '直接使用tools中的name和input_schema。policies里的builtin标识仅用于权限，不是可调用工具。'
                 'mcp_call只能使用mcp_tools中完整id，不得自行拼接。生成新闻直接用generate_news；AI集合稿用generate_digest。'}
