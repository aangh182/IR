from __future__ import annotations

import json
import logging
import sys
import zipfile
from contextlib import closing
from pathlib import Path
from typing import Annotated

import typer

from .config import load_config
from .index.build import build
from .store.db import connect, get_stats, init_db

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="AIC2024 Known-Item Search pipeline",
)


@app.command()
def init() -> None:
    cfg = load_config()
    cfg.keyframes_dir.mkdir(parents=True, exist_ok=True)
    db_path = init_db(cfg.db_path)
    typer.echo(f"database: {db_path}")
    typer.echo(f"artifacts: {cfg.artifacts_dir}")


@app.command()
def stats() -> None:
    cfg = load_config()
    init_db(cfg.db_path)
    with closing(connect(cfg.db_path)) as conn:
        counts = get_stats(conn)
    for key, value in counts.items():
        typer.echo(f"{key:>14}: {value}")


@app.command()
def index(
    corpus: Annotated[Path | None, typer.Option(help="Thư mục corpus, mặc định config.")] = None,
    limit: Annotated[int | None, typer.Option(help="Chỉ index N video đầu tiên.")] = None,
    only: Annotated[
        list[str] | None,
        typer.Option("--only", help="Chỉ chạy bước shots, keyframes và/hoặc follow."),
    ] = None,
    reindex: Annotated[
        bool, typer.Option("--reindex", help="Index lại, tạo generation mới.")
    ] = False,
) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    report = build(cfg, corpus_dir=corpus, limit=limit, steps=only, reindex=reindex)
    typer.echo(
        f"videos={report.videos} shots={report.shots} keyframes={report.keyframes} "
        f"follow_frames={report.follow_frames} "
        f"skipped={report.skipped} failed={report.failed}"
    )
    for error in report.errors:
        typer.echo(f"  - {error}", err=True)
    if report.failed:
        raise typer.Exit(code=1)


@app.command()
def merge(
    shards: Annotated[
        Path | None, typer.Option(help="Thư mục shards; mặc định artifacts/.../shards.")
    ] = None,
    output: Annotated[
        Path | None, typer.Option(help="Thư mục output; mặc định cạnh thư mục shards.")
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option("--model", help="Embedding profile (ví dụ clip, siglip2)."),
    ] = None,
) -> None:
    from .index.merge import merge_shards

    cfg = load_config()
    try:
        report = merge_shards(cfg, shards, output, profile=profile)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(
        f"merged model={cfg.embed_profile(profile).name} "
        f"videos={report.videos} keyframes={report.keyframes} -> {report.output_dir}"
    )


@app.command("export-keyframes")
def export_keyframes(
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="File zip đầu ra; mặc định cạnh artifacts/."),
    ] = None,
) -> None:
    from .kaggle import export_keyframes as run_export

    cfg = load_config()
    target = output or cfg.artifacts_dir.parent / "artifacts_keyframes.zip"
    try:
        path, files = run_export(cfg, target)
    except FileNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"keyframes={files} -> {path}")


@app.command("import-shards")
def import_shards(
    source: Annotated[
        Path, typer.Argument(help="File zip shard tải từ Kaggle, hoặc thư mục đã giải nén.")
    ],
    merge: Annotated[
        bool, typer.Option("--merge/--no-merge", help="Merge ngay sau khi giải nén.")
    ] = True,
    profile: Annotated[
        str | None,
        typer.Option("--model", help="Embedding profile (ví dụ clip, siglip2)."),
    ] = None,
) -> None:
    from .kaggle import import_shards as run_import

    if not source.exists():
        typer.echo(f"Không thấy: {source}", err=True)
        raise typer.Exit(code=1)

    cfg = load_config()
    try:
        report = run_import(cfg, source, merge, profile=profile)
    except (FileNotFoundError, ValueError, zipfile.BadZipFile) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    name = cfg.embed_profile(profile).name
    if report is None:
        typer.echo(f"shards[{name}] -> {cfg.shards_dir_for(name)}")
        return
    typer.echo(
        f"merged model={name} videos={report.videos} keyframes={report.keyframes} "
        f"-> {report.output_dir}"
    )


@app.command("import-objects")
def import_objects(
    source: Annotated[
        Path, typer.Argument(help="File zip object shard tải từ Kaggle, hoặc thư mục đã giải nén.")
    ],
) -> None:
    from .kaggle import import_objects as run_import

    if not source.exists():
        typer.echo(f"Không thấy: {source}", err=True)
        raise typer.Exit(code=1)

    cfg = load_config()
    try:
        report = run_import(cfg, source)
    except (FileNotFoundError, ValueError, zipfile.BadZipFile) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(
        f"objects videos={report.videos} keyframes={report.keyframes} "
        f"labels={report.labels} missing={report.missing}"
    )


@app.command("models")
def models() -> None:
    from .search.service import SearchService

    cfg = load_config()
    entries = SearchService(cfg).models()
    if not entries:
        typer.echo("Chưa cấu hình embedding profile nào.")
        return
    for entry in entries:
        marker = "*" if entry["default"] else " "
        status = "ready" if entry["available"] else "missing"
        count = entry["keyframes"]
        count_text = f"{int(count):,} keyframes" if count is not None else "-"
        boilerplate = entry.get("boilerplate")
        boiler_text = (
            f"{int(boilerplate):,} boiler" if boilerplate is not None else "-"
        )
        typer.echo(
            f"{marker} {str(entry['name']):>10}  {status:>7}  "
            f"dim={entry['dim']:<4}  {count_text:<16}  {boiler_text:<14}  "
            f"{entry['model']}"
        )


@app.command()
def boilerplate(
    profile: Annotated[
        str | None,
        typer.Option("--model", help="Embedding profile (ví dụ clip, siglip2)."),
    ] = None,
    threshold: Annotated[
        float | None, typer.Option(help="Ngưỡng cosine để coi là gần trùng.")
    ] = None,
    min_videos: Annotated[
        int | None, typer.Option("--min-videos", help="Số video khác nhau tối thiểu.")
    ] = None,
    neighbors: Annotated[
        int | None, typer.Option(help="Số láng giềng mỗi frame.")
    ] = None,
    block: Annotated[int | None, typer.Option(help="Số frame mỗi batch.")] = None,
) -> None:
    import logging

    from .index.boilerplate import compute_boilerplate

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    try:
        report = compute_boilerplate(
            cfg, profile, threshold, min_videos, neighbors, block
        )
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    ratio = report.boilerplate / report.keyframes if report.keyframes else 0.0
    typer.echo(
        f"boilerplate model={report.profile} "
        f"{report.boilerplate:,}/{report.keyframes:,} ({ratio:.1%}) "
        f"videos={report.videos} missing={report.missing} "
        f"in {report.elapsed_sec:.1f}s -> {report.mask_path}"
    )


@app.command("objects")
def objects(
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=500)] = 50,
) -> None:
    from .store.db import object_facets

    cfg = load_config()
    init_db(cfg.db_path)
    with closing(connect(cfg.db_path)) as conn:
        facets = object_facets(conn, limit)
    if not facets:
        typer.echo("Chưa có object tag. Chạy notebook Kaggle rồi `uv run ir import-objects <zip>`.")
        return
    current = None
    for facet in facets:
        category = str(facet.get("category") or "")
        if category != current:
            typer.echo(f"[{category}]")
            current = category
        typer.echo(
            f"{facet['label']:>20}  {facet['keyframes']:>8} keyframes  "
            f"{facet['videos']:>5} videos"
        )


@app.command()
def migrate() -> None:
    from .migrate import migrate_layout

    cfg = load_config()
    for message in migrate_layout(cfg):
        typer.echo(message)


@app.command()
def search(
    query: Annotated[
        str, typer.Argument(help="Mô tả sự kiện (tiếng Việt, tự dịch sang tiếng Anh).")
    ],
    top_k: Annotated[int, typer.Option("--top-k", "-k", min=1, max=50)] = 20,
    object_filter: Annotated[
        list[str] | None,
        typer.Option(
            "--object",
            "-o",
            help="Keyframe phải có object với số lượng tối thiểu: label hoặc label:count.",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Embedding profile (ví dụ clip, siglip2)."),
    ] = None,
    include_boilerplate: Annotated[
        bool,
        typer.Option("--include-boilerplate", help="Hiện cả frame boilerplate."),
    ] = False,
    dedup: Annotated[
        bool,
        typer.Option("--dedup/--no-dedup", help="Ẩn ảnh gần trùng trong top-k."),
    ] = True,
    translate: Annotated[
        bool,
        typer.Option("--translate/--no-translate", help="Dịch query sang tiếng Anh."),
    ] = True,
    as_json: Annotated[bool, typer.Option("--json", help="In JSON.")] = False,
) -> None:
    from .search.service import IndexUnavailableError, SearchService

    cfg = load_config()
    init_db(cfg.db_path)
    try:
        response = SearchService(cfg).search(
            query,
            top_k,
            objects=object_filter,
            model=model,
            include_boilerplate=include_boilerplate,
            dedup=dedup,
            translate=None if translate else False,
        )
    except (IndexUnavailableError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(response.model_dump_json(indent=2))
        return

    if response.translated_query and response.translated_query != response.query:
        typer.echo(f"→ en: {response.translated_query}")
    typer.echo(f"{len(response.results)} kết quả · {response.elapsed_ms} ms")
    for rank, hit in enumerate(response.results, start=1):
        typer.echo(
            f"{rank:>2}. {hit.video_id}  {_format_ms(hit.start_ms)} → {_format_ms(hit.end_ms)}  "
            f"score={hit.score:.4f}"
        )
        typer.echo(f"    {hit.keyframe_url}")


@app.command("dres-status")
def dres_status() -> None:
    from .dres import DresClient, DresError

    cfg = load_config()
    client = DresClient.from_config(cfg)
    try:
        user = client._request("GET", "/api/v2/user") or {}
        selection = client.resolve_evaluation()
        evaluation = selection.selected
        task = client.current_task(evaluation.id) if evaluation else None
    except DresError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"user      : {user.get('username')} ({user.get('role')})")
    if evaluation is None:
        typer.echo("evaluation: (chưa chọn)")
    else:
        typer.echo(f"evaluation: {evaluation.name} [{evaluation.status}] {evaluation.id}")
    if task is None:
        typer.echo("task      : (none)")
    else:
        typer.echo(f"task      : {task.name} ({task.task_group}) {task.task_type}")

    if len(selection.active) > 1 or selection.needs_choice:
        typer.echo("")
        typer.echo("Các đề đang ACTIVE — chọn bằng `uv run ir dres-eval <index|id>`:")
        for index, item in enumerate(selection.active, start=1):
            mark = "*" if evaluation and item.id == evaluation.id else " "
            typer.echo(f" {mark}{index}. {item.name}  {item.id}")


@app.command("dres-eval")
def dres_eval(
    target: Annotated[
        str | None,
        typer.Argument(help="Index trong danh sách hoặc evaluation id. Bỏ trống để xem."),
    ] = None,
) -> None:
    from .dres import DresClient, DresError, save_evaluation_id

    cfg = load_config()
    client = DresClient.from_config(cfg)
    try:
        selection = client.resolve_evaluation()
    except DresError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    if target:
        resolved = target
        if target.isdigit():
            index = int(target)
            if not 1 <= index <= len(selection.active):
                typer.echo(f"Index {index} ngoài phạm vi 1..{len(selection.active)}", err=True)
                raise typer.Exit(code=1)
            resolved = selection.active[index - 1].id
        known = {item.id for item in selection.active}
        if selection.selected is not None:
            known.add(selection.selected.id)
        if resolved not in known:
            typer.echo(f"Không thấy evaluation {resolved}", err=True)
            raise typer.Exit(code=1)
        save_evaluation_id(cfg, resolved)
        name = next(
            (item.name for item in selection.active if item.id == resolved), resolved
        )
        typer.echo(f"đã chọn: {name} {resolved}")
        return

    if not selection.active:
        typer.echo("Không có evaluation nào đang ACTIVE")
        return
    typer.echo("Các đề đang ACTIVE:")
    for index, item in enumerate(selection.active, start=1):
        mark = "*" if item.id == client.evaluation_id else " "
        typer.echo(f" {mark}{index}. {item.name}  {item.id}")


@app.command("dres-submit")
def dres_submit(
    video_id: Annotated[
        str | None, typer.Argument(help="Video id, không cần phần mở rộng.")
    ] = None,
    ts_ms: Annotated[
        int | None, typer.Argument(help="Mốc thời gian frame (ms) cho KIS/VKIS/QA.")
    ] = None,
    kind: Annotated[
        str, typer.Option("--kind", help="kis | vkis | qa | trake | raw")
    ] = "kis",
    answer: Annotated[str | None, typer.Option("--answer", help="Câu trả lời cho QA.")] = None,
    frames: Annotated[
        str | None, typer.Option("--frames", help="Frame ids cho TRAKE, cách nhau bởi dấu phẩy.")
    ] = None,
    payload_file: Annotated[
        Path | None, typer.Option("--payload", help="File JSON ApiClientSubmission cho raw.")
    ] = None,
    evaluation: Annotated[
        str | None, typer.Option("--evaluation", help="Evaluation id (mặc định: đề đã chọn).")
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Chỉ in payload, không nộp.")] = False,
) -> None:
    from .dres import (
        DresClient,
        DresError,
        kis_answer,
        qa_answer,
        raw_submission,
        trake_answer,
    )

    kind = kind.lower()
    try:
        if kind == "raw":
            if payload_file is None:
                raise DresError("--kind raw cần --payload <file.json>")
            answers = raw_submission(json.loads(payload_file.read_text(encoding="utf-8")))
        elif kind == "trake":
            if not video_id or not frames:
                raise DresError("--kind trake cần VIDEO_ID và --frames")
            frame_ids = [int(part) for part in frames.split(",") if part.strip()]
            answers = [trake_answer(video_id, frame_ids)]
        elif kind == "qa":
            if not video_id or ts_ms is None or not answer:
                raise DresError("--kind qa cần VIDEO_ID, TS_MS và --answer")
            answers = [qa_answer(answer, video_id, ts_ms)]
        else:
            if not video_id or ts_ms is None:
                raise DresError("KIS/VKIS cần VIDEO_ID và TS_MS")
            answers = [kis_answer(video_id, ts_ms)]
    except (DresError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    body = {"answerSets": [{"answers": answers}]}
    if dry_run:
        typer.echo(json.dumps(body, ensure_ascii=False, indent=2))
        return

    cfg = load_config()
    client = DresClient.from_config(cfg)
    try:
        outcome = client.submit(answers, evaluation_id=evaluation)
    except DresError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"evaluation: {client.evaluation_id or evaluation or '(active)'}")
    typer.echo(f"submission: {outcome.verdict} (HTTP {outcome.http_status})")
    if outcome.description:
        typer.echo(f"description: {outcome.description}")


@app.command()
def serve(reload: bool = False) -> None:
    import uvicorn

    cfg = load_config()
    uvicorn.run("ir.api.main:app", host=cfg.api.host, port=cfg.api.port, reload=reload)


def _format_ms(value: int) -> str:
    seconds, milliseconds = divmod(max(0, value), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}.{milliseconds:03d}"
    return f"{minutes:02d}:{seconds:02d}.{milliseconds:03d}"


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    app()


if __name__ == "__main__":
    main()
