"""Build the static research index from journal headings and metadata."""
import argparse
import json
import re
from collections import defaultdict
from csv import DictReader
from datetime import date, datetime
from html import escape
from html.parser import HTMLParser
from itertools import groupby
from pathlib import Path
from shutil import copytree
from urllib.parse import urlsplit

HOME_POST_LIMIT = 6

CATEGORIES = {
    "backtest": "백테스트",
    "knowledge-graph": "지식그래프",
    "research": "연구 기록",
    "validation": "설계와 검증",
    "evaluation": "실험 설계",
}

READING_PRIORITIES = {
    "P1": "우선 읽기",
    "P2": "확장 읽기",
    "P3": "심화 읽기",
}


REVIEW_SECTIONS = {
    "method": "데이터·방법론",
    "contribution": "핵심 기여",
    "result": "주요 결과",
    "insight": "FINTOS 인사이트",
}


class ArticleMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}
        self.headings = []
        self.heading = None

    def handle_starttag(self, tag, attrs):
        if tag == "h1":
            self.heading = []
        if tag == "meta":
            attributes = dict(attrs)
            name = attributes.get("name")
            if name and name.startswith("fintos:"):
                if name in self.fields:
                    raise ValueError(f"duplicate metadata {name}")
                self.fields[name] = (attributes.get("content") or "").strip()


    def handle_data(self, data):
        if self.heading is not None:
            self.heading.append(data)

    def handle_endtag(self, tag):
        if tag == "h1" and self.heading is not None:
            self.headings.append(" ".join("".join(self.heading).split()))
            self.heading = None


def read_posts(source):
    posts = []
    for path in sorted((source / "journal").glob("*/index.html")):
        parser = ArticleMetadata()
        try:
            parser.feed(path.read_text(encoding="utf-8"))
            fields = parser.fields
            if len(parser.headings) != 1 or not parser.headings[0]:
                raise ValueError("expected exactly one non-empty article h1")
            title = parser.headings[0]
            summary, category, stamp = (
                fields[f"fintos:{key}"] for key in ("summary", "category", "published")
            )
            label = fields.get("fintos:topic", category)
            if label not in CATEGORIES:
                raise ValueError(f"unsupported article topic {label!r}")
            published = datetime.fromisoformat(stamp)
            if not (title and summary and category in CATEGORIES and published.tzinfo and
                    date.fromisoformat(path.parent.name[:10]) == published.date()):
                raise ValueError("expected title, summary, supported category and zoned publication time matching the folder date")
        except (KeyError, ValueError) as error:
            raise ValueError(f"{path}: {error}") from error
        posts.append(dict(path=path.parent.name, title=title, summary=summary,
                          category=category, label=label, published=published, stamp=stamp))
    # Stable folder order also applies when several articles share a publication time.
    return sorted(posts, key=lambda post: post["published"], reverse=True)


def article(post, prefix, heading):
    published = post["published"]
    when = f"{published.year}년 {published.month}월 {published.day}일"
    category = post["label"]
    href = escape(prefix + post["path"] + "/", quote=True)
    return (
        f'          <article class="journal-entry" data-entry data-category="{category}" data-year="{published.year}">\n'
        f'            <p class="journal-meta"><span>{CATEGORIES[category]}</span>'
        f'<time datetime="{escape(post["stamp"], quote=True)}">{when}</time></p>\n'
        f'            <{heading}><a href="{href}">{escape(post["title"])}</a></{heading}>\n'
        f'            <p class="journal-summary">{escape(post["summary"])}</p>\n'
        '          </article>'
    )


def replace(template, marker, content):
    begin, end = f"<!-- {marker}:start -->", f"<!-- {marker}:end -->"
    if template.count(begin) != 1 or template.count(end) != 1:
        raise ValueError(f"expected one {marker} marker pair")
    start = template.index(begin) + len(begin)
    stop = template.index(end, start)
    return template[:start] + "\n" + content + "\n" + template[stop:]


def render_library(source):
    with (source / "library/reading-index.csv").open(encoding="utf-8-sig", newline="") as stream:
        papers = list(DictReader(stream))
    if not papers:
        raise ValueError("No papers found in the library")
    paper_ids = set()
    groups = {priority: [] for priority in READING_PRIORITIES}
    for rank, paper in enumerate(papers, 1):
        paper_id = paper["id"]
        if (paper_id in paper_ids or not paper_id.startswith("Q") or not paper_id[1:].isdigit()
                or int(paper["rank"]) != rank or paper["priority"] not in groups
                or not 1900 <= int(paper["year"]) <= 2100
                or not all(paper[key].strip() for key in ("topic", "title", "summary", *REVIEW_SECTIONS, "basis"))):
            raise ValueError(f"Invalid library record {paper_id} at rank {rank}")
        paper_ids.add(paper_id)
        for field in ("primary_source", "pdf_source", "source"):
            if field == "pdf_source" and not paper[field]:
                continue
            url = urlsplit(paper[field])
            if url.scheme != "https" or not url.hostname or url.username or url.password:
                raise ValueError(f"Invalid {field} for {paper_id}")

    labels = read_library_labels(source, papers)
    labels_by_paper = defaultdict(list)
    for label in labels:
        for paper in label["records"]:
            labels_by_paper[paper["id"]].append(label)
    missing = paper_ids - labels_by_paper.keys()
    if missing:
        raise ValueError(f"Papers without library labels: {', '.join(sorted(missing))}")
    for paper in papers:
        groups[paper["priority"]].append(paper_article(paper, labels_by_paper[paper["id"]], "labels/"))

    template = (source / "library/index.html").read_text(encoding="utf-8")
    topics = sorted({paper["topic"] for paper in papers})
    pdf_count = sum(bool(paper["pdf_source"]) for paper in papers)
    template = replace(template, "library-stats", (
        f'    <p class="post-meta">문헌 {len(papers)}편 · 주제 {len(topics)}개 · 공개 PDF 링크 {pdf_count}편</p>'
    ))
    template = replace(template, "library-topics", "\n".join(
        f'            <option value="{escape(topic)}">{escape(topic)}</option>'
        for topic in topics
    ))
    template = replace(template, "library-years", "\n".join(
        f'            <option value="{year}">{year}년</option>'
        for year in sorted({int(paper["year"]) for paper in papers}, reverse=True)
    ))
    template = replace(template, "library-labels", label_links(labels))
    catalog = replace(template, "library-catalog", "\n".join(
        f'      <section class="journal-year" data-group aria-labelledby="reading-{priority}">\n'
        f'        <h2 id="reading-{priority}">{READING_PRIORITIES[priority]}</h2>\n'
        + "\n".join(articles)
        + "\n      </section>"
        for priority, articles in groups.items() if articles
    ))

    return catalog, labels, labels_by_paper


def read_library_labels(source, papers):
    labels = json.loads((source / "library/label-definitions.json").read_text(encoding="utf-8"))
    valid_ids = {paper["id"] for paper in papers}
    valid_topics = {topic.strip() for paper in papers for topic in paper["topic"].split(";")}
    used_slugs = set()
    for label in labels:
        slug = label["id"]
        topics, ids = set(label["topics"]), set(label["papers"])
        if (not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) or slug in used_slugs
                or topics - valid_topics or ids - valid_ids or not label["aliases"]
                or not all(label[key].strip() for key in ("name", "purpose", "group"))):
            raise ValueError(f"Invalid library label: {slug}")
        used_slugs.add(slug)
        members = [paper for paper in papers if paper["id"] in ids or
                   topics.intersection(topic.strip() for topic in paper["topic"].split(";"))]
        if not members:
            raise ValueError(f"Library label has no papers: {slug}")
        label["records"] = members
    return labels


def label_links(labels):
    sections = defaultdict(list)
    for label in labels:
        sections[label["group"]].append(
            f'<li><a href="labels/{label["id"]}/">'
            f'<strong>{escape(label["name"])}</strong> <span>{len(label["records"])}편</span>'
            f'<small>{escape(label["purpose"])}</small></a></li>'
        )
    return '<div class="library-labels">' + "\n".join(
        f'<section><h3>{escape(group)}</h3><ul>{"".join(items)}</ul></section>'
        for group, items in sections.items()
    ) + '</div>'


def paper_article(paper, labels, label_prefix):
    fields = {key: escape(value) for key, value in paper.items()}
    rank = fields["rank"]
    tags = " ".join(
        f'<a href="{label_prefix}{label["id"]}/">{escape(label["name"])}</a>' for label in labels
    )
    bibliographic = " · ".join(fields[key] for key in ("authors", "venue") if fields[key])
    pdf_link = f' · <a href="{fields["pdf_source"]}">공개 PDF</a>' if fields["pdf_source"] else ""
    review_sections = "".join(
        f'              <dt>{label}</dt><dd>{fields[key]}</dd>\n'
        for key, label in REVIEW_SECTIONS.items()
    )
    return (
        '        <article class="journal-entry" data-entry '
        f'id="{fields["id"]}" data-category="{fields["topic"]}" data-year="{fields["year"]}">\n'
        f'          <p class="journal-meta"><span>{fields["topic"]}</span>'
        f'<time datetime="{fields["year"]}">{fields["year"]}</time> · '
        f'{rank}순위 · {fields["id"]} · {fields["priority"]}</p>\n'
        f'          <h3><a href="{fields["primary_source"]}">{fields["title"]}</a></h3>\n'
        f'          <p class="journal-meta">{bibliographic}{pdf_link}</p>\n'
        f'          <p class="journal-summary">{fields["summary"]}</p>\n'
        f'          <div class="paper-tags" aria-label="라벨">{tags}</div>\n'
        '          <details class="paper-review">\n'
        '            <summary>상세 요약</summary>\n'
        '            <dl>\n'
        f'{review_sections}'
        '            </dl>\n'
        f'            <p class="journal-meta">검토 근거 · {fields["basis"]} · '
        f'<a href="{fields["source"]}">검토 자료</a></p>\n'
        '          </details>\n'
        '        </article>'
    )


def write_library_labels(source, destination, labels, labels_by_paper):
    library = destination / "library"
    template = (source / "library/label-page.html").read_text(encoding="utf-8")
    (library / "label-page.html").unlink()
    (library / "label-definitions.json").unlink()
    index = []
    for label in labels:
        slug, records = label["id"], label["records"]
        path = library / "labels" / slug
        path.mkdir(parents=True)
        meta = {key: label[key] for key in ("id", "name", "purpose", "group", "aliases")}
        index.append(dict(meta, count=len(records), href=f"labels/{slug}/", json=f"labels/{slug}/index.json"))
        items = [
            dict({key: paper[key] for key in ("id", "title", "summary", "evidence", "primary_source")},
                 year=int(paper["year"]), href=f"./#{paper['id']}", detail=f"../../papers/{paper['id']}.json")
            for paper in records
        ]
        write_json(path / "index.json", dict(meta, papers=items))
        page = template.replace("{{TITLE}}", escape(label["name"]))
        page = page.replace("{{PURPOSE}}", escape(label["purpose"])).replace("{{COUNT}}", str(len(records)))
        (path / "index.html").write_text(replace(page, "label-papers", "\n".join(
            paper_article(paper, labels_by_paper[paper["id"]], "../") for paper in records
        )), encoding="utf-8")

    papers = {paper["id"]: paper for label in labels for paper in label["records"]}
    detail_dir = library / "papers"
    detail_dir.mkdir()
    for paper_id, paper in papers.items():
        write_json(detail_dir / f"{paper_id}.json", dict(
            paper, labels=[label["id"] for label in labels_by_paper[paper_id]]
        ))
    write_json(library / "labels.json", {
        "schema_version": 1,
        "lookup": "Match a label by name, purpose or aliases. Open only its JSON index, then the detail JSON for relevant paper IDs. Resolve URLs relative to the JSON document that contains them.",
        "paper_count": len(papers),
        "labels": index,
    })


def write_json(path, content):
    path.write_text(json.dumps(content, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")


def build(source, destination):
    posts = read_posts(source)
    if not posts:
        raise ValueError("No published posts found")
    home = (source / "index.html").read_text(encoding="utf-8")
    archive = (source / "journal/index.html").read_text(encoding="utf-8")
    research = [post for post in posts if post["category"] in ("backtest", "research")]
    featured = next((post for post in research if post["category"] == "backtest"), posts[0])
    featured_href = escape(f'journal/{featured["path"]}/', quote=True)
    home = replace(home, "featured-post", (
        f'      <h1 id="title"><a href="{featured_href}">{escape(featured["title"])}</a></h1>\n'
        f'      <p class="featured-summary">{escape(featured["summary"])}</p>\n'
        f'      <a class="featured-read" href="{featured_href}">연구 글 읽기</a>'
    ))
    remaining = [post for post in (research or posts) if post != featured][:HOME_POST_LIMIT]
    home = replace(home, "latest-posts", "\n".join(article(post, "journal/", "h3") for post in remaining))
    editions = []
    for year, entries in groupby(posts, key=lambda post: post["published"].year):
        editions.append(f'      <section class="journal-year" data-group aria-labelledby="year-{year}">\n'
                        f'        <h2 id="year-{year}">{year}년</h2>\n'
                        + "\n".join(article(post, "", "h3") for post in entries)
                        + "\n      </section>")
    archive = replace(archive, "archive-posts", "\n".join(editions))
    categories = {post["label"] for post in posts}
    archive = replace(archive, "category-options", "\n".join(
        f'          <option value="{key}">{label}</option>' for key, label in CATEGORIES.items() if key in categories))
    archive = replace(archive, "year-options", "\n".join(
        f'          <option value="{year}">{year}년</option>'
        for year in sorted({post["published"].year for post in posts}, reverse=True)))
    library, labels, labels_by_paper = render_library(source)
    copytree(source, destination)
    (destination / "index.html").write_text(home, encoding="utf-8")
    (destination / "journal/index.html").write_text(archive, encoding="utf-8")
    (destination / "library/index.html").write_text(library, encoding="utf-8")
    write_library_labels(source, destination, labels, labels_by_paper)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="New output directory for the generated site")
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1] / "site"
    if args.destination.resolve().is_relative_to(source):
        parser.error("output must be outside the source site")
    build(source, args.destination)
