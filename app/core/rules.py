"""What should run next. Idempotent: called after ingest and on every keeper cycle."""

from domain.models import Arena, Recording

from .models import Asset, Run, TrackerTemplate, Worker
from .tools import ARCHIVE, CROP, CROP_FALLBACK_WARNING, CROP_SAME_RESULT_AS, FLYTRACKER, tool


def crop_still_good(raw) -> bool:
    """An earlier crop version that cuts exactly what the current one would: its last done run of this video
    found every arena (no whole grid cell cut out)."""
    run = (Run.objects.filter(tool__code=CROP["code"], tool__version__in=CROP_SAME_RESULT_AS, inputs=raw,
                              status=Run.Status.DONE).order_by("-pk").first())
    if run is None:
        return False
    return not any(CROP_FALLBACK_WARNING in w for a in run.outputs.all() for w in a.warnings)


def plan_runs() -> int:
    """raw_video without a crop run -> new pending crop run. Failed runs are left for a person to requeue.

    A new crop version crops every recording again (crops can always be made again from raw), unless an earlier
    version's crops are what it would cut anyway (CROP_SAME_RESULT_AS); pending runs of an older version are
    cancelled, since no worker offers it any more.
    """
    created = 0
    crop = tool(CROP)
    Run.objects.filter(tool__code=crop.code, status=Run.Status.PENDING).exclude(tool=crop).update(
        status=Run.Status.CANCELLED)
    raws = (Asset.objects.filter(type__code="raw_video", status=Asset.Status.OK)
            .exclude(recording__status=Recording.Status.REJECTED).select_related("recording"))
    for raw in raws:
        if Run.objects.filter(tool=crop, inputs=raw).exclude(status=Run.Status.CANCELLED).exists():
            continue
        if crop_still_good(raw):
            continue
        run = Run.objects.create(tool=crop, recording=raw.recording)
        run.inputs.add(raw)
        created += 1
    return created + plan_tracking() + plan_archive()


def archive_offered() -> bool:
    """Archiving starts once the admin lets a machine with the archive do it (Machines -> tools)."""
    key = str(tool(ARCHIVE))
    return any(key in (w.tools or []) for w in Worker.objects.filter(enabled=True))


def plan_archive() -> int:
    """Raw video on the NAS whose arenas are cut out (current crops done, no crop waiting) -> archive run.

    Afterwards the raw video lives only in the archive. Crops made again later (new crop version, changed arenas)
    are then made by the machine that holds the archive.
    """
    if not archive_offered():
        return 0
    created = 0
    archive, crop = tool(ARCHIVE), tool(CROP)
    raws = Asset.objects.filter(type__code="raw_video", archived_at__isnull=True).select_related("recording")
    for raw in raws:
        crops = Run.objects.filter(tool__code="crop", inputs=raw).exclude(status=Run.Status.CANCELLED)
        if not (crops.filter(tool=crop, status=Run.Status.DONE).exists() or crop_still_good(raw)):
            continue
        if crops.filter(status__in=[Run.Status.PENDING, Run.Status.RUNNING, Run.Status.COMMITTING]).exists():
            continue
        if Run.objects.filter(tool=archive, inputs=raw).exclude(status=Run.Status.CANCELLED).exists():
            continue                                    # done, under way, or failed (a person looks at it)
        run = Run.objects.create(tool=archive, recording=raw.recording)
        run.inputs.add(raw)
        created += 1
    return created


def latest_crop_runs() -> list[int]:
    """Per recording, the last crop run that finished: its crops are the ones in use."""
    latest = {}
    for pk, rec in (Run.objects.filter(tool__code=CROP["code"], status=Run.Status.DONE).order_by("pk")
                    .values_list("pk", "recording_id")):
        latest[rec] = pk
    return list(latest.values())


def plan_tracking() -> int:
    """crop_video of a valid arena, from its recording's latest crop, with an active template -> flytracker run."""
    created = 0
    flytracker = tool(FLYTRACKER)
    templates = {t.layout_id: t for t in TrackerTemplate.objects.filter(active=True).select_related("asset")}
    crops = (Asset.objects.filter(type__code="crop_video", status=Asset.Status.OK, arena__status=Arena.Status.OK,
                                  produced_by_id__in=latest_crop_runs())
             .exclude(recording__status=Recording.Status.REJECTED).select_related("recording", "arena"))
    for crop in crops:
        template = templates.get(crop.recording.layout_id)
        if template is None:
            continue                                    # shown on the recording page as "no tracker template"
        if Run.objects.filter(tool=flytracker, inputs=crop).exclude(status=Run.Status.CANCELLED).exists():
            continue
        run = Run.objects.create(tool=flytracker, recording=crop.recording, arena=crop.arena)
        run.inputs.add(crop, template.asset)
        created += 1
    return created
