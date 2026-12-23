"""Generate the SDK reference Markdown from source with griffe2md, which never imports the SDK.

docs/capabilities.json maps each entry's label to a PostHog/sdk-specs capability, shown in
the sdk-specs README's order. A type mapped there shows in its capability's section, not
under Types. Its `utils` lists the Client members that go to SDK utils, and its `next` maps
labels that only the next major has.

    python bin/docs_scripts/generate_markdown.py --sdk-specs DIR [--major 8]
"""

import argparse
import copy
import json
import logging
import re
from pathlib import Path

import griffe
import griffe2md

ROOT = Path(__file__).resolve().parents[2]
TYPES = """args.OptionalCaptureArgs feature_flag_evaluations.FeatureFlagEvaluations types.FeatureFlagResult
types.FeatureFlag types.FlagsAndPayloads types.UnresolvedFlagReason feature_flags.InconclusiveMatchError
feature_flags.RequiresServerEvaluation capture_send.CaptureError tracing.span.Span emails.Emails
emails.AsyncEmails emails.EmailError emails.SendEmailResult emails.EmailWarning emails.EmailStatus
args.OptionalSetArgs emails.TemplateEmailArgs emails.CodeEmailArgs emails.EmailTracking emails.EmailAttachment
workload_identity.WorkloadIdentity workload_identity.WorkloadExchangeEvent
workload_identity.WorkloadIdentityError workload_identity.file_subject_token
workload_identity.gcp_subject_token""".split()
UTILS = """integrations.django.PosthogContextMiddleware integrations.drf.exception_handler
integrations.drf.create_exception_handler integrations.flask.PosthogFlaskIntegration
integrations.asgi.PosthogASGIMiddleware integrations.celery.PosthogCeleryIntegration
request.set_socket_options request.enable_keep_alive request.disable_connection_reuse""".split()
FIRST = ["setup", "capture", "identify"]
ROLE = re.compile(
    r":(?:py:)?(?:meth|func|class|attr|obj|data|exc|mod|const):`~?([^`]+)`"
)
CONFIG = {
    **griffe2md.default_config,
    "docstring_section_style": "table",
    "show_root_full_path": False,
    "show_signature_annotations": True,
    "separate_signature": True,
    "heading_level": 3,
}


def clean(obj) -> None:
    """Strips Sphinx roles, and the Category section the JSON docs read, from the docstrings."""
    for o in [obj, *(m for m in obj.members.values() if not m.is_alias)]:
        if o.docstring:
            text = ROLE.sub(r"`\1`", o.docstring.value)
            head, _, tail = text.partition("\nCategory:\n")
            text = head.rstrip() + "".join(f"\n{t}" for t in tail.split("\n")[1:])
            o.docstring.value = re.sub(r"(?<!`)``([^`]+)``(?!`)", r"`\1`", text)


def signature(name, function, *_, **__) -> str:
    """griffe2md's signature template gives an unannotated parameter the previous one's
    annotation and drops `async`, so griffe writes the signature instead. Private
    parameters, which start with `_`, are left out."""
    prefix = "async " if "async" in function.labels else ""
    public = copy.copy(function)
    public.parameters = griffe.Parameters(
        *(p for p in function.parameters if not p.name.startswith("_"))
    )
    # A constructor is called by its class's name.
    name = function.parent.name if function.name == "__init__" else str(name).strip()
    return prefix + public.signature(name=name)


def whole_summaries(build):
    """griffe2md's summary tables keep the first line of each docstring, which can stop
    mid-sentence, so they keep the whole first paragraph instead."""

    def section(objects, **kwargs):
        out = build(objects, **kwargs)
        docstrings = {o.name: o.docstring for o in objects}
        for item in out.value:
            if docstring := docstrings[item.name]:
                item.description = " ".join(docstring.value.split("\n\n", 1)[0].split())
        return out

    return section


ENV = griffe2md.prepare_env()
ENV.filters["format_signature"] = signature
for kind in ("functions", "classes", "attributes"):
    ENV.filters[f"as_{kind}_section"] = whole_summaries(
        ENV.filters[f"as_{kind}_section"]
    )


def fold_parameter_tables(md: str) -> str:
    """Fold 4-column parameter tables into 2 columns (Name | Description)."""
    out, in_params = [], False
    for line in md.splitlines():
        if line == "Name | Type | Description | Default":
            out.append("Name | Description")
            in_params = True
            continue
        if in_params:
            if line.startswith("---- |"):
                out.append("---- | -----------")
                continue
            if not line.strip() or not line.startswith("`"):
                in_params = False
            else:
                parts = re.split(r"(?<!\\) \| ", line)
                if len(parts) == 4:
                    name, typ, desc, default = (p.strip() for p in parts)
                    cells = []
                    if typ:
                        cells.append(f"{typ}.")
                    if desc:
                        if default and desc[-1] not in ".!?:":
                            desc += "."
                        cells.append(desc)
                    if default == "*required*":
                        cells.append("Required.")
                    elif default:
                        cells.append(f"Default: {default}.")
                    out.append(f"{name} | {' '.join(cells)}")
                    continue
        out.append(line)
    return "\n".join(out)


def unwrap_prose(md: str) -> str:
    """Join hard-wrapped lines inside prose paragraphs and bullet items."""
    out, in_fence = [], False
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        stripped = line.strip()
        is_special = (
            not stripped
            or stripped.startswith(("#", "|", "<", "**", "Bases:", "----"))
            or " | " in line
            or bool(re.match(r"^(?:[-*]|\d+\.) ", stripped))
        )
        prev = out[-1] if out else ""
        prev_stripped = prev.strip()
        prev_is_joinable = (
            bool(prev_stripped)
            and not prev_stripped.startswith(("#", "|", "<", "**", "Bases:", "----"))
            and " | " not in prev
            and not prev.lstrip().startswith("```")
        )
        if not is_special and prev_is_joinable:
            out[-1] = f"{prev.rstrip()} {stripped}"
        else:
            out.append(line)
    return "\n".join(out)


def entry(obj, name: str) -> str:
    template = ENV.get_template(f"{obj.kind.value}.md.jinja")
    md = template.render(**griffe2md.prepare_context(obj, CONFIG))
    # Annotation links point at anchors this page doesn't have.
    md = re.sub(r"\[([^\]]+)\]\(#[\w.]+\)", r"\1", md)
    # The site reads Markdown as MDX 1: HTML must be JSX, and braces in <code> are expressions.
    md = re.sub(r"<code>(.*?)</code>", r"`\1`", md.replace("<br>", "<br />"))
    # A parameter documented only in the docstring, like a **kwargs key, isn't required.
    md = re.sub(r"^(`\w+` \|  \| .*) \| \*required\*$", r"\1 | ", md, flags=re.M)
    # An unannotated function's Returns row starts with " | ", which GFM shifts into Type.
    md = re.sub(r"(Type \| Description\n---- \| -----------\n) \| ", r"\1- | ", md)
    md = fold_parameter_tables(md)
    md = unwrap_prose(md)
    return re.sub(r"^### .*$", f"### `{name}`", md.strip(), count=1, flags=re.M)


def methods(cls) -> list:
    """Public methods and properties, and `__init__`."""
    return [
        m
        for n, m in cls.members.items()
        if not m.is_alias
        and (m.is_function or "property" in m.labels)
        and (not n.startswith("_") or n == "__init__")
    ]


def label(prefix: str, m) -> str:
    return f"{prefix}(...)" if m.name == "__init__" else f"{prefix}.{m.name}"


def capabilities(checkout: str) -> dict[str, str]:
    """Each sdk-specs capability's slug and title in sentence case, in the README's order."""
    readme = (Path(checkout) / "README.md").read_text()
    rows = re.findall(
        r"^\| ([^|]+?) \| \[`openspec/specs/([a-z0-9-]+)/spec\.md`\]", readme, re.M
    )
    acronyms = {"id": "ID", "ai": "AI", "http": "HTTP", "mcp": "MCP"}
    titles = {
        s: " ".join(acronyms.get(w.lower(), w.lower()) for w in n.split())
        for n, s in rows
    }
    # Setup, capture and identify come first; the rest follow the README.
    order = [*FIRST, *(s for s in titles if s not in FIRST)]
    return {s: titles[s][0].upper() + titles[s][1:] for s in order if s in titles}


def has(pkg, path: str) -> bool:
    try:
        pkg[path]
        return True
    except KeyError:
        return False


def reference(pkg, caps: dict[str, str], current: bool) -> list[str]:
    """`current` is false for a next major, which can remove what the map names."""
    order = {slug: i for i, slug in enumerate(caps)}
    utils, types = ([pkg[p] for p in paths if has(pkg, p)] for paths in (UTILS, TYPES))
    module = [
        m
        for n, m in pkg.members.items()
        if not m.is_alias and m.is_function and not n.startswith("_")
    ]
    sync, asyncs = (
        methods(pkg["client.Client"]),
        methods(pkg["async_client.AsyncClient"]),
    )
    found = {label("Client", m) for m in sync} | {
        label("AsyncClient", m) for m in asyncs
    }
    found |= {f"posthog.{m.name}" for m in module} | {o.name for o in types}
    for obj in [*sync, *asyncs, *module, *utils, *types]:
        clean(obj)
    data = json.loads((ROOT / "docs/capabilities.json").read_text())
    utils_names, later = set(data.pop("utils")), data.pop("next", {})
    mapped = {**later, **data}
    for name, slug in mapped.items():
        if current and name not in found and name not in later:
            raise SystemExit(f"docs/capabilities.json: no symbol for {name}")
        if slug not in caps:
            raise SystemExit(
                f"docs/capabilities.json: {name}: {slug} isn't in sdk-specs"
            )
    for name in sorted(found - mapped.keys() - utils_names):
        if name.startswith("Client"):
            raise SystemExit(f"docs/capabilities.json: map {name} or add it to utils")
    client = [(mapped.get(label("Client", m)), m) for m in sync]
    asyncs = sorted(
        ((mapped.get(label("AsyncClient", m)), m) for m in asyncs),
        key=lambda e: order.get(e[0] or "", len(order)),
    )
    out = []
    for slug, title in caps.items():
        tagged = [entry(m, label("Client", m)) for t, m in client if t == slug]
        tagged += [entry(o, o.name) for o in types if mapped.get(o.name) == slug]
        if tagged:
            out += [f"## {title}", *tagged]
    out += ["## SDK utils", *(entry(m, label("Client", m)) for t, m in client if not t)]
    out += [entry(o, f"posthog.{o.path.removeprefix('posthog.')}") for o in utils]
    out += ["## AsyncClient", "Needs the `async` extra, `posthog[async]`."]
    out += [entry(m, label("AsyncClient", m)) for _, m in asyncs]
    out += ["## Module functions", *(entry(m, f"posthog.{m.name}") for m in module)]
    return out + [
        "## Types",
        *(entry(o, o.name) for o in types if o.name not in mapped),
    ]


def front_matter(title: str, sections: list[str]) -> str:
    """The docs site's front matter. Its ToC lists the page's H2 sections only."""
    toc = []
    for heading in [s[3:] for s in sections if s.startswith("## ")]:
        anchor = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        toc.append(f'  - value: "{heading}"\n    url: {anchor}\n    depth: 0')
    head = [f'title: "{title}"', "sidebar: Docs", "showTitle: true"]
    head += [
        "contentMaxWidthClass: max-w-full",
        "platformLogo: python",
        "tableOfContents:",
        *toc,
    ]
    return "\n".join(["---", *head, "---"])


def nest(markdown: str) -> str:
    """Moves each heading down one level and drops the H1. Code stays as written."""
    out, in_fence = [], False
    for line in markdown.strip().split("\n"):
        in_fence ^= bool(re.match(r"\s*```", line))
        if in_fence or not re.match(r"#{1,5} ", line):
            out.append(line)
        elif not line.startswith("# "):
            out.append("#" + line)
    return "\n".join(out)


def migration_page(guides: list[str]) -> list[str]:
    """The migration page. One guide's H1 becomes the page title, so the page shows one title."""
    title = "PostHog Python SDK migration guides"
    if len(guides) == 1 and guides[0].startswith("# "):
        heading, _, rest = guides[0].partition("\n")
        title, guides = heading[2:].strip(), [rest.strip()]
    head = f"---\ntitle: {json.dumps(title)}\nsidebar: Docs\nshowTitle: true\n---"
    return [head, *guides]


def getting_started(major: int) -> str:
    """docs/getting-started.md for one major. Its install line pins that major, so a
    reader never installs a major the page doesn't describe."""
    text = (ROOT / "docs/getting-started.md").read_text()
    if "{major}" not in text:
        raise SystemExit("docs/getting-started.md: the install line must pin {major}")
    pinned = text.replace("{major}", str(major))
    return nest(pinned.replace("{next_major}", str(major + 1)))


def write(name: str, sections: list[str]) -> None:
    (ROOT / "references" / name).write_text("\n\n".join(sections) + "\n")
    print(f"wrote references/{name}")


def main() -> None:
    args = argparse.ArgumentParser(description="Generate the SDK reference Markdown.")
    args.add_argument("--sdk-specs", required=True, help="PostHog/sdk-specs checkout")
    args.add_argument(
        "--major", type=int, help="target major, defaults to the declared one"
    )
    opts = args.parse_args()
    logging.getLogger("griffe").setLevel(logging.ERROR)
    pkg = griffe.load(
        "posthog",
        search_paths=[str(ROOT)],
        docstring_parser="google",
        # A Returns section is one return value, even when its description wraps.
        docstring_options={"returns_multiple_items": False},
        resolve_aliases=False,
    )
    declared = int(
        (ROOT / "posthog/version.py").read_text().split('"')[1].split(".")[0]
    )
    major = opts.major or declared
    started = getting_started(major)
    body = [
        "## Getting started",
        started,
        *reference(pkg, capabilities(opts.sdk_specs), declared >= major),
    ]
    title = f"PostHog Python SDK {major}.x"
    write(f"posthog-python-{major}.md", [front_matter(title, body), *body])
    if declared >= major:
        write(
            "posthog-python-reference.md",
            [front_matter("PostHog Python SDK", body), *body],
        )
    if guides := sorted((ROOT / "docs").glob("migration-*.md"), reverse=True):
        write(
            "posthog-python-migration.md",
            migration_page([g.read_text().strip() for g in guides]),
        )


if __name__ == "__main__":
    main()
