from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import inspect
import mimetypes
import os
import re
import sys
import textwrap
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from email.utils import parsedate_to_datetime, format_datetime
from html import unescape
from pathlib import Path
import subprocess
from typing import Sequence

import boto3
import feedparser
import yaml
from botocore.exceptions import ClientError, NoCredentialsError
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parents[1]
INPUTS_DIR = BASE_DIR / "inputs"
OUTPUTS_DIR = BASE_DIR / "outputs"
SPEC_FILE = INPUTS_DIR / "spec.md"
FEEDS_FILE = INPUTS_DIR / "feeds.yaml"

DEFAULT_NEWS_WINDOW_HOURS = 36
DEFAULT_NEWS_MAX_ITEMS = 12
SUMMARY_MAX_CHARS = 320
ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM_NS = "http://www.w3.org/2005/Atom"

ET.register_namespace("itunes", ITUNES_NS)
ET.register_namespace("atom", ATOM_NS)

BRIEFING_SYSTEM_PROMPT = (
    "You are a senior data-focused analyst. Every morning you prepare an English briefing "
    "covering modern data platforms, governance, and AI in data engineering. "
    "Your output must stay factual, grounded in the provided sources, and follow the requested format."
)

PODCAST_SYSTEM_PROMPT = (
    "You are an experienced data podcast scriptwriter. "
    "You transform structured briefings into engaging English monologues suitable for a morning listen. "
    "Stay factual, use smooth transitions, keep a professional yet friendly tone, and motivate the audience to return tomorrow."
)


@dataclass
class FeedConfig:
    name: str
    url: str


@dataclass
class NewsItem:
    source: str
    title: str
    link: str
    summary: str
    published: dt.datetime


@dataclass
class ProviderConfig:
    provider: str
    api_key: str
    model: str
    temperature: float
    max_output_tokens: int


@dataclass
class PiperConfig:
    binary: Path
    model: Path
    speaker: str | None
    output_format: str
    extra_args: Sequence[str]


@dataclass
class EdgeTTSConfig:
    voice: str
    rate: str | None
    pitch: str | None
    output_format: str
    output_ext: str


@dataclass
class PodcastMetadata:
    title: str
    description: str
    link: str
    language: str
    author: str
    owner_name: str
    owner_email: str
    image_url: str
    category: str
    max_items: int


@dataclass
class S3Config:
    bucket: str
    region: str
    audio_prefix: str
    feed_key: str
    base_url: str
    feed_url: str
    object_acl: str | None
    metadata: PodcastMetadata


def load_provider_config() -> ProviderConfig:
    """Load LLM provider configuration from environment variables."""
    load_dotenv()
    provider = os.getenv("MODEL_PROVIDER", "openai").strip().lower()
    model_override = os.getenv("MODEL_NAME")
    temperature = float(os.getenv("MODEL_TEMPERATURE", "0.7"))
    max_tokens = int(os.getenv("MODEL_MAX_TOKENS", "800"))

    if provider == "openai":
        api_key_var = "OPENAI_API_KEY"
        default_model = "gpt-4o-mini"
    elif provider == "groq":
        api_key_var = "GROQ_API_KEY"
        default_model = "llama-3.3-70b-versatile"
    else:
        raise ValueError(
            f"Unknown model provider '{provider}'. Set MODEL_PROVIDER to 'openai' or 'groq'."
        )

    api_key = os.getenv(api_key_var)
    if not api_key:
        raise RuntimeError(
            f"{api_key_var} is not set. Add it to your .env file or export it as an environment variable."
        )

    model = model_override or default_model
    return ProviderConfig(
        provider=provider,
        api_key=api_key,
        model=model,
        temperature=temperature,
        max_output_tokens=max_tokens,
    )


def load_piper_config() -> PiperConfig | None:
    """Read Piper CLI configuration from environment variables."""
    load_dotenv()
    binary_raw = os.getenv("PIPER_BINARY")
    model_raw = os.getenv("PIPER_MODEL_PATH")

    if not binary_raw or not model_raw:
        return None

    binary_path = Path(binary_raw).expanduser()
    model_path = Path(model_raw).expanduser()

    if not binary_path.exists():
        raise FileNotFoundError(
            f"Piper binary not found at {binary_path}. Set PIPER_BINARY to the Piper executable."
        )
    if not model_path.exists():
        raise FileNotFoundError(
            f"Piper model file not found at {model_path}. Set PIPER_MODEL_PATH to a valid Piper voice."
        )

    speaker = (os.getenv("PIPER_SPEAKER") or "").strip() or None
    output_format = (os.getenv("PIPER_OUTPUT_FORMAT") or "wav").strip().lower()
    extra_args_raw = os.getenv("PIPER_EXTRA_ARGS")
    extra_args = extra_args_raw.split() if extra_args_raw else []

    return PiperConfig(
        binary=binary_path,
        model=model_path,
        speaker=speaker,
        output_format=output_format,
        extra_args=tuple(extra_args),
    )


def load_edge_tts_config() -> EdgeTTSConfig | None:
    """Load Edge TTS settings from environment variables."""
    load_dotenv()
    voice = (os.getenv("EDGE_TTS_VOICE") or "en-US-JennyNeural").strip()

    rate = (os.getenv("EDGE_TTS_RATE") or "").strip() or None
    pitch = (os.getenv("EDGE_TTS_PITCH") or "").strip() or None
    output_format = (
        os.getenv("EDGE_TTS_OUTPUT_FORMAT")
        or "audio-24khz-48kbitrate-mono-mp3"
    ).strip()
    output_ext = (os.getenv("EDGE_TTS_OUTPUT_EXT") or "mp3").strip().lstrip(".")

    return EdgeTTSConfig(
        voice=voice,
        rate=rate,
        pitch=pitch,
        output_format=output_format,
        output_ext=output_ext,
    )


def load_s3_config() -> S3Config | None:
    """Load S3 upload and podcast metadata configuration."""
    load_dotenv()
    bucket = (os.getenv("S3_AUDIO_BUCKET") or "").strip()
    if not bucket:
        return None

    region = (
        os.getenv("AWS_REGION")
        or os.getenv("AWS_DEFAULT_REGION")
        or "us-east-1"
    ).strip()
    prefix_raw = (os.getenv("S3_AUDIO_PREFIX") or "").strip()
    audio_prefix = prefix_raw if not prefix_raw or prefix_raw.endswith("/") else prefix_raw + "/"
    feed_key = (os.getenv("S3_FEED_KEY") or "feed.xml").strip()
    object_acl = (os.getenv("S3_OBJECT_ACL") or "").strip() or None

    metadata = PodcastMetadata(
        title=os.getenv("PODCAST_TITLE", "Daily Data Briefing").strip() or "Daily Data Briefing",
        description=os.getenv("PODCAST_DESCRIPTION", "Data platform and AI updates.").strip()
        or "Data platform and AI updates.",
        link=os.getenv("PODCAST_LINK", "https://example.com").strip(),
        language=os.getenv("PODCAST_LANGUAGE", "en").strip() or "en",
        author=os.getenv("PODCAST_AUTHOR", "").strip(),
        owner_name=os.getenv("PODCAST_OWNER_NAME", "").strip(),
        owner_email=os.getenv("PODCAST_OWNER_EMAIL", "").strip(),
        image_url=os.getenv("PODCAST_IMAGE_URL", "").strip(),
        category=os.getenv("PODCAST_CATEGORY", "Technology").strip() or "Technology",
        max_items=int(os.getenv("PODCAST_MAX_ITEMS", "30")),
    )

    base_url = f"https://{bucket}.s3.{region}.amazonaws.com/"
    feed_url = base_url + feed_key

    return S3Config(
        bucket=bucket,
        region=region,
        audio_prefix=audio_prefix,
        feed_key=feed_key,
        base_url=base_url,
        feed_url=feed_url,
        object_acl=object_acl,
        metadata=metadata,
    )


def load_feed_config(path: Path = FEEDS_FILE) -> list[FeedConfig]:
    """Load RSS/Atom feed configuration."""
    if not path.exists():
        raise FileNotFoundError(f"Could not find feed configuration: {path}")

    raw_config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    feeds: list[FeedConfig] = []
    for entry in raw_config.get("feeds", []):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        url = str(entry.get("url") or "").strip()
        if not name or not url:
            continue
        feeds.append(FeedConfig(name=name, url=url))

    if not feeds:
        raise ValueError("feeds.yaml does not contain any valid feed entries.")

    return feeds


def load_daily_spec() -> str:
    """Read daily specification for the prompt."""
    if not SPEC_FILE.exists():
        raise FileNotFoundError(f"Could not find briefing spec file: {SPEC_FILE}")
    return SPEC_FILE.read_text(encoding="utf-8").strip()


def parse_entry_datetime(entry: feedparser.FeedParserDict, default: dt.datetime) -> dt.datetime:
    """Extract publication datetime from feed entry, fallback to default."""
    for key in ("published_parsed", "updated_parsed"):
        struct_time = entry.get(key)
        if struct_time:
            return dt.datetime.fromtimestamp(calendar.timegm(struct_time), tz=dt.timezone.utc)

    for key in ("published", "updated"):
        value = entry.get(key)
        if value:
            try:
                parsed = parsedate_to_datetime(value)
            except (TypeError, ValueError):
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            else:
                parsed = parsed.astimezone(dt.timezone.utc)
            return parsed

    return default


def clean_summary(text: str) -> str:
    """Strip HTML, collapse whitespace and clamp summary length."""
    if not text:
        return ""
    text_no_tags = re.sub(r"<[^>]+>", " ", text)
    text_unescaped = unescape(text_no_tags)
    collapsed = re.sub(r"\s+", " ", text_unescaped).strip()
    if len(collapsed) > SUMMARY_MAX_CHARS:
        collapsed = collapsed[: SUMMARY_MAX_CHARS].rstrip() + "..."
    return collapsed


def fetch_news_items(
    feeds: Sequence[FeedConfig],
    window_hours: int,
    max_items: int,
) -> list[NewsItem]:
    """Fetch and filter feed entries within the desired time window."""
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(hours=window_hours)
    items: list[NewsItem] = []
    seen_links: set[str] = set()

    for feed in feeds:
        try:
            parsed = feedparser.parse(feed.url, agent="DailyDataPodcaster/0.1")
        except Exception as err:  # pragma: no cover - network related
            print(f"⚠️  Failed to load feed '{feed.name}': {err}", file=sys.stderr)
            continue

        for entry in getattr(parsed, "entries", []):
            published = parse_entry_datetime(entry, now)
            if published < cutoff:
                continue

            title = (entry.get("title") or "").strip()
            link = (entry.get("link") or entry.get("id") or feed.url).strip()
            if link in seen_links:
                continue
            seen_links.add(link)

            summary_raw = entry.get("summary") or entry.get("description") or ""
            summary = clean_summary(summary_raw)

            items.append(
                NewsItem(
                    source=feed.name,
                    title=title,
                    link=link,
                    summary=summary,
                    published=published,
                )
            )

    items.sort(key=lambda item: item.published, reverse=True)
    return items[:max_items]


def format_news_context(items: Sequence[NewsItem]) -> str:
    """Prepare readable context block for the language model."""
    if not items:
        return (
            "No fresh article was found in the selected time window. "
            "Be transparent about limited data and recommend trustworthy sources to follow."
        )

    blocks: list[str] = []
    for idx, item in enumerate(items, start=1):
        published_local = item.published.astimezone().strftime("%Y-%m-%d %H:%M %Z")
        block = textwrap.dedent(
            f"""
            {idx}. Source: {item.source}
               Headline: {item.title or 'Untitled'}
               Published: {published_local}
               Summary: {item.summary or 'No summary provided'}
               Link: {item.link}
            """
        ).strip()
        blocks.append(block)

    return "\n".join(blocks)


def build_briefing_prompt(spec: str, news_items: Sequence[NewsItem]) -> str:
    """Combine daily spec with contextual instructions."""
    today = dt.datetime.now(tz=dt.timezone.utc).astimezone()
    today_str = today.strftime("%Y-%m-%d")
    context_block = format_news_context(news_items)
    return (
        f"Today's date: {today_str}.\n"
        f"Briefing requirements:\n{spec}\n\n"
        "You have the following clips from RSS/Atom sources (newest first):\n"
        f"{context_block}\n\n"
        "Follow the requested structure, stay verifiable, and call out if the available data is thin."
    )


def build_podcast_prompt(briefing: str) -> str:
    """Create prompt that transforms structured briefing into podcast script."""
    return textwrap.dedent(
        f"""
        Convert the following briefing into a concise podcast monologue (about 3–4 minutes, ~450–600 words):

        {briefing}

        Script guidelines:
        - Preserve every key fact and source, but present them as smooth storytelling.
        - Open with a friendly welcome and set the context for today's episode.
        - Treat each news item as its own segment with natural transitions (e.g., "let's move on", "another highlight").
        - Reference the source by publication name only—never spell out URLs or raw links.
        - Finish with 1–2 takeaways and a concrete call to action inviting listeners back tomorrow.
        - Do not read or invent web addresses; if it helps, say "according to <source>".
        - Rewrite any Markdown, bullet markers, or quoted labels into natural spoken English. Never verbalize symbols such as asterisks, backticks, brackets, or code fences.
        - Replace section headings or bullet lists with radio-style phrasing ("First up...", "Key takeaway...").
        - Tone: professional yet approachable, aimed at practitioners in modern data platforms.
        - Do not invent new facts beyond the briefing.
        """
    ).strip()


def call_model(
    config: ProviderConfig,
    system_prompt: str,
    prompt: str,
    *,
    max_tokens: int | None = None,
) -> str:
    """Call selected LLM provider and return generated text."""
    system_message = {"role": "system", "content": system_prompt}
    user_message = {"role": "user", "content": prompt}
    effective_max_tokens = max_tokens or config.max_output_tokens

    if config.provider == "openai":
        from openai import OpenAI  # lazy import to allow optional dependency

        client = OpenAI(api_key=config.api_key)
        response = client.responses.create(  # type: ignore[call-arg]
            model=config.model,
            temperature=config.temperature,
            max_output_tokens=effective_max_tokens,
            input=[system_message, user_message],
        )
        return response.output_text

    if config.provider == "groq":
        from groq import Groq

        client = Groq(api_key=config.api_key)
        response = client.chat.completions.create(  # type: ignore[call-arg]
            model=config.model,
            temperature=config.temperature,
            max_tokens=effective_max_tokens,
            messages=[system_message, user_message],
        )
        return response.choices[0].message.content  # type: ignore[index]

    raise ValueError(f"Provider '{config.provider}' is not supported.")


def synthesize_with_piper(
    script_path: Path,
    output_audio: Path,
    config: PiperConfig,
) -> None:
    """Invoke Piper CLI to convert text into speech."""
    command: list[str] = [
        str(config.binary),
        "--model",
        str(config.model),
        "--output_file",
        str(output_audio),
        "--input_file",
        str(script_path),
    ]

    if config.output_format:
        command.extend(["--output_format", config.output_format])
    if config.speaker:
        command.extend(["--speaker", config.speaker])
    if config.extra_args:
        command.extend(config.extra_args)

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        raise RuntimeError(
            "Piper synthesis failed. "
            f"Command: {' '.join(command)}\nSTDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        )


async def synthesize_with_edge_tts(
    text: str,
    output_audio: Path,
    config: EdgeTTSConfig,
) -> None:
    """Use edge-tts to render speech from text."""
    import edge_tts  # lazy import to keep dependency optional

    kwargs = {"voice": config.voice}
    if config.rate:
        kwargs["rate"] = config.rate
    if config.pitch:
        kwargs["pitch"] = config.pitch

    signature = inspect.signature(edge_tts.Communicate)
    if "output_format" in signature.parameters and config.output_format:
        kwargs["output_format"] = config.output_format

    communicate = edge_tts.Communicate(text, **kwargs)

    if "output_format" not in signature.parameters and config.output_format:
        try:
            communicate.output_format = config.output_format
        except AttributeError:
            pass

    await communicate.save(str(output_audio))


def create_feed_root(config: S3Config) -> ET.Element:
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    meta = config.metadata

    def set_text(tag: str, value: str) -> None:
        if value:
            ET.SubElement(channel, tag).text = value

    set_text("title", meta.title)
    set_text("link", meta.link)
    set_text("description", meta.description)
    set_text("language", meta.language)

    if meta.author:
        ET.SubElement(channel, f"{{{ITUNES_NS}}}author").text = meta.author

    owner = ET.SubElement(channel, f"{{{ITUNES_NS}}}owner")
    if meta.owner_name:
        ET.SubElement(owner, f"{{{ITUNES_NS}}}name").text = meta.owner_name
    if meta.owner_email:
        ET.SubElement(owner, f"{{{ITUNES_NS}}}email").text = meta.owner_email

    if meta.image_url:
        ET.SubElement(channel, f"{{{ITUNES_NS}}}image", {"href": meta.image_url})

    if meta.category:
        ET.SubElement(channel, f"{{{ITUNES_NS}}}category", {"text": meta.category})

    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        {"href": config.feed_url, "rel": "self", "type": "application/rss+xml"},
    )

    return rss


def ensure_channel_metadata(channel: ET.Element, config: S3Config) -> None:
    meta = config.metadata

    def update_text(tag: str, value: str) -> None:
        if not value:
            return
        elem = channel.find(tag)
        if elem is None:
            elem = ET.SubElement(channel, tag)
        elem.text = value

    update_text("title", meta.title)
    update_text("link", meta.link)
    update_text("description", meta.description)
    update_text("language", meta.language)

    if meta.author:
        author_elem = channel.find(f"{{{ITUNES_NS}}}author")
        if author_elem is None:
            author_elem = ET.SubElement(channel, f"{{{ITUNES_NS}}}author")
        author_elem.text = meta.author

    owner_elem = channel.find(f"{{{ITUNES_NS}}}owner")
    if owner_elem is None and (meta.owner_name or meta.owner_email):
        owner_elem = ET.SubElement(channel, f"{{{ITUNES_NS}}}owner")
    if owner_elem is not None:
        if meta.owner_name:
            name_elem = owner_elem.find(f"{{{ITUNES_NS}}}name")
            if name_elem is None:
                name_elem = ET.SubElement(owner_elem, f"{{{ITUNES_NS}}}name")
            name_elem.text = meta.owner_name
        if meta.owner_email:
            email_elem = owner_elem.find(f"{{{ITUNES_NS}}}email")
            if email_elem is None:
                email_elem = ET.SubElement(owner_elem, f"{{{ITUNES_NS}}}email")
            email_elem.text = meta.owner_email

    if meta.image_url:
        image_elem = channel.find(f"{{{ITUNES_NS}}}image")
        if image_elem is None:
            image_elem = ET.SubElement(channel, f"{{{ITUNES_NS}}}image")
        image_elem.attrib["href"] = meta.image_url

    if meta.category:
        category_elem = channel.find(f"{{{ITUNES_NS}}}category")
        if category_elem is None:
            category_elem = ET.SubElement(channel, f"{{{ITUNES_NS}}}category")
        category_elem.attrib["text"] = meta.category

    atom_link = channel.find(f"{{{ATOM_NS}}}link")
    if atom_link is None:
        atom_link = ET.SubElement(channel, f"{{{ATOM_NS}}}link")
    atom_link.attrib.update({"href": config.feed_url, "rel": "self", "type": "application/rss+xml"})


def upload_audio_file(audio_path: Path, config: S3Config):
    s3_client = boto3.client("s3", region_name=config.region)
    audio_key = f"{config.audio_prefix}{audio_path.name}"
    mime_type = mimetypes.guess_type(audio_path.name)[0] or "audio/mpeg"
    extra_args: dict[str, str] = {"ContentType": mime_type}
    print(
        "Uploading audio to S3...",
        f"bucket={config.bucket}",
        f"key={audio_key}",
        f"mime={mime_type}",
        f"acl={config.object_acl or 'none'}",
    )
    try:
        if config.object_acl:
            extra_args_with_acl = dict(extra_args, ACL=config.object_acl)
            try:
                s3_client.upload_file(
                    str(audio_path), config.bucket, audio_key, ExtraArgs=extra_args_with_acl
                )
            except ClientError as err:
                if err.response.get("Error", {}).get("Code") != "AccessControlListNotSupported":
                    raise
                # Retry without ACL when bucket ownership is enforced.
                print(
                    "⚠️  Bucket does not allow ACLs (AccessControlListNotSupported); retrying upload without ACL.",
                    file=sys.stderr,
                )
                s3_client.upload_file(
                    str(audio_path), config.bucket, audio_key, ExtraArgs=extra_args
                )
        else:
            s3_client.upload_file(
                str(audio_path), config.bucket, audio_key, ExtraArgs=extra_args
            )
    except ClientError as err:
        raise RuntimeError(
            f"Failed to upload {audio_path} to s3://{config.bucket}/{audio_key}: {err}"
        ) from err

    audio_url = config.base_url + audio_key
    audio_size = audio_path.stat().st_size
    return s3_client, audio_url, audio_size


def upload_audio_and_update_feed(
    audio_path: Path,
    audio_url: str,
    audio_size: int,
    script_text: str,
    run_started: dt.datetime,
    s3_client,
    config: S3Config,
) -> None:
    print(
        "Updating podcast feed...",
        f"bucket={config.bucket}",
        f"feed_key={config.feed_key}",
        f"max_items={config.metadata.max_items}",
    )
    try:
        response = s3_client.get_object(Bucket=config.bucket, Key=config.feed_key)
        feed_body = response["Body"].read()
        print(
            "Existing feed found:",
            f"size={len(feed_body)} bytes",
            f"etag={response.get('ETag')}",
        )
        rss_root = ET.fromstring(feed_body)
    except ClientError as err:
        if err.response.get("Error", {}).get("Code") == "NoSuchKey":
            print("No existing feed detected; creating a new one from scratch.")
            rss_root = create_feed_root(config)
        else:
            raise
    except ET.ParseError as parse_err:
        print(
            f"⚠️  Existing feed is invalid XML ({parse_err}). Creating a fresh feed.",
            file=sys.stderr,
        )
        rss_root = create_feed_root(config)
    except NoCredentialsError as err:
        raise RuntimeError(f"AWS credentials not available: {err}") from err

    channel = rss_root.find("channel")
    if channel is None:
        channel = ET.SubElement(rss_root, "channel")

    ensure_channel_metadata(channel, config)

    # Remove existing item with same GUID if present
    for existing_item in channel.findall("item"):
        guid_elem = existing_item.find("guid")
        if guid_elem is not None and guid_elem.text == audio_url:
            channel.remove(existing_item)
            break

    item = ET.Element("item")
    episode_date_str = run_started.astimezone().strftime("%Y-%m-%d")
    title_elem = ET.SubElement(item, "title")
    title_elem.text = f"{episode_date_str} - {config.metadata.title}"
    cleaned_description = script_text.strip()
    ET.SubElement(item, "description").text = cleaned_description
    ET.SubElement(item, f"{{{ITUNES_NS}}}summary").text = cleaned_description
    pub_date = format_datetime(run_started)
    ET.SubElement(item, "pubDate").text = pub_date
    guid_elem = ET.SubElement(item, "guid")
    guid_elem.text = audio_url
    guid_elem.attrib["isPermaLink"] = "false"
    enclosure_type = mimetypes.guess_type(audio_path.name)[0] or "audio/mpeg"
    ET.SubElement(
        item,
        "enclosure",
        {
            "url": audio_url,
            "length": str(audio_size),
            "type": enclosure_type,
        },
    )

    existing_items = channel.findall("item")
    channel_items: list[ET.Element] = []
    for existing_item in existing_items:
        channel.remove(existing_item)
        channel_items.append(existing_item)

    channel_items.append(item)

    def get_pubdate(elem: ET.Element) -> dt.datetime:
        pub = elem.findtext("pubDate")
        if not pub:
            return dt.datetime.min.replace(tzinfo=dt.timezone.utc)
        try:
            parsed = parsedate_to_datetime(pub)
        except (TypeError, ValueError):
            return dt.datetime.min.replace(tzinfo=dt.timezone.utc)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed

    channel_items.sort(key=get_pubdate, reverse=True)
    max_items = max(1, config.metadata.max_items)
    for elem in channel_items[:max_items]:
        channel.append(elem)

    rss_bytes = ET.tostring(rss_root, encoding="utf-8", xml_declaration=True)
    print(
        "Writing feed to S3...",
        f"items={len(channel.findall('item'))}",
        f"bytes={len(rss_bytes)}",
    )
    put_kwargs = {
        "Bucket": config.bucket,
        "Key": config.feed_key,
        "Body": rss_bytes,
        "ContentType": "application/rss+xml",
    }
    if config.object_acl:
        put_kwargs["ACL"] = config.object_acl

    s3_client.put_object(**put_kwargs)

def save_output(content: str, *, prefix: str, moment: dt.datetime | None = None) -> Path:
    """Persist generated text to a dated markdown file."""
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    moment = moment or dt.datetime.now()
    timestamp = moment.strftime("%Y-%m-%d_%H-%M")
    output_path = OUTPUTS_DIR / f"{prefix}_{timestamp}.md"
    output_path.write_text(content, encoding="utf-8")
    return output_path


def main() -> None:
    config: ProviderConfig | None = None
    piper_config: PiperConfig | None = None
    edge_config: EdgeTTSConfig | None = None
    s3_config: S3Config | None = None
    load_dotenv()
    tts_engine = (os.getenv("TTS_ENGINE") or "none").strip().lower()
    try:
        config = load_provider_config()
        if tts_engine == "piper":
            piper_config = load_piper_config()
        elif tts_engine == "edge_tts":
            edge_config = load_edge_tts_config()
        elif tts_engine in {"", "none"}:
            tts_engine = "none"
        else:
            raise ValueError(
                "Unknown TTS_ENGINE. Use 'piper', 'edge_tts', or leave it empty."
            )
        s3_config = load_s3_config()
        feeds = load_feed_config()
        window_hours = int(os.getenv("NEWS_WINDOW_HOURS", str(DEFAULT_NEWS_WINDOW_HOURS)))
        max_items = int(os.getenv("NEWS_MAX_ITEMS", str(DEFAULT_NEWS_MAX_ITEMS)))
        news_items = fetch_news_items(feeds, window_hours, max_items)
        spec = load_daily_spec()
        briefing_prompt = build_briefing_prompt(spec, news_items)
        print(
            f"Loaded {len(news_items)} articles from the last {window_hours} hours."
        )
        run_started = dt.datetime.now(dt.timezone.utc)
        briefing_text = call_model(config, BRIEFING_SYSTEM_PROMPT, briefing_prompt)
        podcast_prompt = build_podcast_prompt(briefing_text)
        script = call_model(config, PODCAST_SYSTEM_PROMPT, podcast_prompt)
    except Exception as exc:
        provider_hint = config.provider if config else "provider"
        status_code = getattr(exc, "status_code", None)
        error_code = getattr(exc, "code", None)
        if status_code == 429:
            print(
                f"❌ Quota exhausted: provider '{provider_hint}' returned 429 (insufficient_quota). "
                "Check your billing setup and available credits.",
                file=sys.stderr,
            )
        elif error_code == "model_decommissioned":
            print(
                "❌ The selected model was decommissioned by the provider. Review the model list "
                "(e.g. https://console.groq.com/docs) and update MODEL_NAME.",
                file=sys.stderr,
            )
        else:
            print(f"❌ Failed to generate the podcast: {exc}", file=sys.stderr)
        sys.exit(1)

    print("\n=== Structured briefing ===\n")
    print(briefing_text)
    briefing_path = save_output(briefing_text, prefix="daily_briefing", moment=run_started)
    print(f"\nBriefing saved to: {briefing_path}")

    print("\n=== Podcast script ===\n")
    print(script)
    podcast_path = save_output(script, prefix="daily_podcast", moment=run_started)
    print(f"\nPodcast saved to: {podcast_path}")

    audio_path: Path | None = None
    s3_client = None
    audio_url: str | None = None
    audio_size: int | None = None

    if piper_config:
        audio_path = podcast_path.with_suffix(f".{piper_config.output_format}")
        try:
            synthesize_with_piper(podcast_path, audio_path, piper_config)
        except Exception as tts_error:  # noqa: BLE001
            print(
                f"⚠️  Piper synthesis failed: {tts_error}."
                " Podcast text is still available for manual TTS.",
                file=sys.stderr,
            )
        else:
            print(f"Audio rendered via Piper: {audio_path}")
    elif edge_config:
        audio_path = podcast_path.with_suffix(f".{edge_config.output_ext}")
        try:
            asyncio.run(
                synthesize_with_edge_tts(script, audio_path, edge_config)
            )
        except Exception as tts_error:  # noqa: BLE001
            print(
                f"⚠️  Edge TTS synthesis failed: {tts_error}."
                " Podcast text is still available for manual TTS.",
                file=sys.stderr,
            )
        else:
            print(f"Audio rendered via Edge TTS: {audio_path}")
    else:
        if tts_engine == "piper":
            print("Piper is not configured correctly; skipping automatic speech rendering.")
        elif tts_engine == "edge_tts":
            print("Edge TTS is not configured correctly; skipping automatic speech rendering.")
        else:
            print("No TTS engine configured; skipping automatic speech rendering.")

    if s3_config and audio_path and audio_path.exists():
        try:
            s3_client, audio_url, audio_size = upload_audio_file(audio_path, s3_config)
            upload_audio_and_update_feed(
                audio_path=audio_path,
                audio_url=audio_url,
                audio_size=audio_size,
                script_text=script,
                run_started=run_started,
                s3_client=s3_client,
                config=s3_config,
            )
        except Exception as s3_error:  # noqa: BLE001
            print(
                f"⚠️  Failed to upload or update RSS feed: {s3_error}.",
                file=sys.stderr,
            )
        else:
            print(f"Audio uploaded to S3: {audio_url}")
            print(f"Feed updated at: {s3_config.feed_url}")


if __name__ == "__main__":
    main()
