"""
Create timesheet from Toggl CSV export.

For example:

https://track.toggl.com/reports/detailed/period/prevMonth > ↓ > CSV

uv run timesheet.py Toggl_time_entries_2025-01-01_to_2025-01-31.csv

uv run timesheet.py Toggl_time_entries_2025-01-01_to_2025-01-31.csv --pdf
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import re
import sys
from collections import defaultdict
from pathlib import Path
from xml.sax.saxutils import escape

import tomllib
from prettytable import PrettyTable
from prettytable import TableStyle as PrettyTableStyle

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "prettytable>=3.14",
#   "reportlab",
#   "rich",
# ]
# ///


# GitHub references like "python/cpython#156181"
GITHUB_REF = re.compile(r"(?<![\w/])([A-Za-z0-9][\w.-]*/[\w.-]+)#(\d+)\b")


def linkify_github(text: str) -> str:
    """Mark up GitHub references as links for a reportlab Paragraph."""
    link = (
        r'<link href="https://github.com/\1/issues/\2" color="blue"><u>\1#\2</u></link>'
    )
    return GITHUB_REF.sub(link, escape(text))


def read_config(filename: str) -> dict[str, Any]:
    path = Path(filename)
    if not path.exists():
        return {}

    with path.open("rb") as f:
        return tomllib.load(f)


def read_csv(filename: str) -> list[dict[str, Any]]:
    with open(filename, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def parse_duration(duration_str: str) -> dt.timedelta:
    hours, minutes, seconds = map(int, duration_str.split(":"))
    return dt.timedelta(hours=hours, minutes=minutes, seconds=seconds)


def round_minutes(duration: dt.timedelta) -> int:
    """Round to the nearest minute, as task rows are displayed"""
    return round(duration.total_seconds() / 60)


def format_duration(duration: dt.timedelta) -> str:
    hours, minutes = divmod(round_minutes(duration), 60)
    return f"{hours:02}:{minutes:02}"


def format_hhmm(minutes: int) -> str:
    """Format whole minutes as h:mm"""
    return f"{minutes // 60}:{minutes % 60:02}"


def week_start(date: dt.date) -> dt.date:
    """Monday of the week containing date"""
    return date - dt.timedelta(days=date.weekday())


def week_number(week: dt.date) -> int:
    """ISO week number of the week containing date"""
    return week.isocalendar().week


def week_label(week: dt.date, first: dt.date, last: dt.date) -> str:
    """Mon-Sun week range, clipped to the period being reported"""
    start = max(week, first)
    end = min(week + dt.timedelta(days=6), last)
    return f"{start} - {end}"


def month_range(path: Path) -> tuple[dt.date, dt.date] | None:
    """First and last day of the month in a toggl-YYYY-MM.csv filename"""
    try:
        year, month = (int(p) for p in path.stem.removeprefix("toggl-").split("-"))
        first = dt.date(year, month, 1)
    except ValueError:
        return None
    next_first = (first + dt.timedelta(days=31)).replace(day=1)
    return first, next_first - dt.timedelta(days=1)


def split_by_period(
    data: list[dict[str, Any]], first: dt.date, last: dt.date
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split rows into those dated within first..last inclusive, and the rest"""
    inside, outside = [], []
    for row in data:
        date = dt.date.fromisoformat(row["Start date"])
        (inside if first <= date <= last else outside).append(row)
    return inside, outside


def task_key(row: dict[str, Any]) -> tuple[str, str, str, str]:
    """Task-row grouping used for the report"""
    return (row["Start date"], row["Client"], row["Project"], row["Description"])


def day_minutes(data: list[dict[str, Any]]) -> dict[dt.date, int]:
    """Daily totals: sum of each task row's duration rounded to the minute"""
    groups: dict[tuple[str, str, str, str], dt.timedelta] = defaultdict(dt.timedelta)
    for row in data:
        groups[task_key(row)] += parse_duration(row["Duration"])
    minutes: dict[dt.date, int] = defaultdict(int)
    for key, duration in groups.items():
        minutes[dt.date.fromisoformat(key[0])] += round_minutes(duration)
    return dict(minutes)


def week_minutes(data: list[dict[str, Any]]) -> dict[dt.date, int]:
    """Weekly totals: sum of each task row's duration rounded to the minute"""
    minutes: dict[dt.date, int] = defaultdict(int)
    for day, total in day_minutes(data).items():
        minutes[week_start(day)] += total
    return dict(minutes)


def get_day_suffix(day: int) -> str:
    if 4 <= day <= 20 or 24 <= day <= 30:
        return "th"
    else:
        return ["st", "nd", "rd"][day % 10 - 1]


def make_key_table(key: dict[str, str]) -> PrettyTable:
    key_table = PrettyTable()
    key_table.set_style(PrettyTableStyle.SINGLE_BORDER)
    key_table.title = "Key"
    key_table.header = False
    key_table.align = "l"
    for code, description in key.items():
        key_table.add_row([code, description])
    return key_table


def daily_table_data(minutes: dict[dt.date, int]) -> list[list[str]]:
    """Rows for an hours-per-day table: header, one row per day, total"""
    rows = [["Day", "h:mm"]]
    rows += [[str(day), format_hhmm(minutes[day])] for day in sorted(minutes)]
    rows.append(["Total", format_hhmm(sum(minutes.values()))])
    return rows


def make_daily_table(minutes: dict[dt.date, int]) -> PrettyTable:
    header, *rows = daily_table_data(minutes)
    daily_table = PrettyTable()
    daily_table.set_style(PrettyTableStyle.SINGLE_BORDER)
    daily_table.title = "Hours per day"
    daily_table.field_names = header
    daily_table.align["Day"] = "l"
    daily_table.align["h:mm"] = "r"
    for row in rows[:-1]:
        daily_table.add_row(row)
    daily_table.add_divider()
    daily_table.add_row(rows[-1])
    return daily_table


def weekly_table_data(
    minutes: dict[dt.date, int], first: dt.date, last: dt.date
) -> list[list[str]]:
    """Rows for an hours-per-week table: header, one row per week, total"""
    rows = [["Week", "Dates", "h:mm", "hh.dd"]]
    rows += [
        [
            str(week_number(week)),
            week_label(week, first, last),
            format_hhmm(minutes[week]),
            f"{minutes[week] / 60:.2f}",
        ]
        for week in sorted(minutes)
    ]
    total = sum(minutes.values())
    rows.append(["", "Total", format_hhmm(total), f"{total / 60:.2f}"])
    return rows


def make_weekly_table(
    minutes: dict[dt.date, int], first: dt.date, last: dt.date
) -> PrettyTable:
    header, *rows = weekly_table_data(minutes, first, last)
    weekly_table = PrettyTable()
    weekly_table.set_style(PrettyTableStyle.SINGLE_BORDER)
    weekly_table.title = "Hours per week"
    weekly_table.field_names = header
    weekly_table.align["Dates"] = "l"
    weekly_table.align["h:mm"] = "r"
    weekly_table.align["hh.dd"] = "r"
    for row in rows[:-1]:
        weekly_table.add_row(row)
    weekly_table.add_divider()
    weekly_table.add_row(rows[-1])
    return weekly_table


def pdf_labels(
    period: tuple[dt.date, dt.date] | None, today: dt.date
) -> tuple[str, str]:
    """Filename and title for a single-month report, defaulting to last month."""
    month = today.replace(day=1) - dt.timedelta(days=1)
    if period:
        first, last = period
        if first.year == last.year and first.month == last.month:
            month = first
    return f"{month:%Y-%m}-STF-timesheet.pdf", f"{month:%B %Y} Timesheet"


def create_pdf(
    table: PrettyTable,
    filename: str | None,
    name: str,
    key: dict[str, str],
    linkify_github_refs: bool = False,
    weekly: dict[dt.date, int] | None = None,
    period: tuple[dt.date, dt.date] | None = None,
    daily: dict[dt.date, int] | None = None,
) -> None:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.platypus import (
        KeepTogether,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    current_date = dt.datetime.now().astimezone()
    default_filename, title = pdf_labels(period, current_date.date())
    if filename is None:
        filename = default_filename
    pdf = SimpleDocTemplate(filename, pagesize=landscape(A4))
    elements = []

    # Add title
    styles = getSampleStyleSheet()
    title_style_26pt = ParagraphStyle(
        "Title26pt", parent=styles["Title"], fontSize=26, fontName="Helvetica"
    )
    title_style_15pt_grey = ParagraphStyle(
        "Title15ptGrey",
        parent=styles["Title"],
        fontSize=15,
        textColor=colors.HexColor("#6f6f6f"),
        fontName="Helvetica",
    )

    elements.append(Paragraph(title, title_style_26pt))
    elements.append(Spacer(1, 6))
    formatted_date = (
        f"{current_date.day}{get_day_suffix(current_date.day)} "
        f"{current_date.strftime('%B %Y')}"
    )
    elements.append(
        Paragraph(
            f"Sovereign Tech Fellowship, {name}, {formatted_date}",
            title_style_15pt_grey,
        )
    )

    # Convert PrettyTable to list of lists
    table_data = [list(table.field_names)] + [list(row) for row in table.rows]

    # Make GitHub references in the tasks clickable
    col = table_data[0].index("Task")
    tasks = [row[col] for row in table_data[1:]]
    widths = [None] * len(table_data[0])
    if linkify_github_refs and any(GITHUB_REF.search(task) for task in tasks):
        task_style = ParagraphStyle(
            "Task", fontName="Helvetica", fontSize=10, alignment=TA_CENTER
        )
        # Pin the width, else reportlab shrinks the column to its longest word
        widths[col] = 12 + max(stringWidth(t, "Helvetica", 10) for t in tasks)
        for row in table_data[1:]:
            row[col] = Paragraph(linkify_github(row[col]), task_style)

    # Create a table with the data
    pdf_table = Table(table_data, colWidths=widths, repeatRows=1)

    # Set the style for the table
    style = TableStyle(
        [
            ("BACKGROUND", (0, 0), (-1, 0), colors.grey),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 12),
            ("BACKGROUND", (0, 1), (-1, -1), colors.beige),
            ("GRID", (0, 0), (-1, 0), 1, colors.black),  # Header row grid
            ("LINEABOVE", (0, -2), (-1, -2), 1, colors.black),
            # Underline above total row
        ]
    )

    # Add conditional row separators
    previous_date = None
    for i, row in enumerate(table.rows, start=1):
        current_date = row[0]
        if current_date and previous_date and current_date != previous_date:
            style.add("LINEABOVE", (0, i), (-1, i), 1, colors.black)
        if current_date:
            previous_date = current_date

    pdf_table.setStyle(style)

    summaries = []

    # Add the hours per week included in this timesheet,
    # with week ranges clipped to the month being reported
    if weekly and period:
        weekly_data = [["Hours per week", "", "", ""]]
        weekly_data += weekly_table_data(weekly, *period)
        weekly_table = Table(weekly_data)
        weekly_table.setStyle(
            TableStyle(
                [
                    ("SPAN", (0, 0), (-1, 0)),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.grey),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
                    ("FONTNAME", (0, 0), (-1, 1), "Helvetica-Bold"),
                    ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                    ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
                    ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
                    ("BACKGROUND", (0, 1), (-1, -1), colors.beige),
                    ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                    ("BOX", (0, 0), (-1, -1), 1, colors.black),
                    ("LINEBELOW", (0, 0), (-1, 1), 1, colors.black),
                    ("LINEABOVE", (0, -1), (-1, -1), 1, colors.black),
                ]
            )
        )
        summaries.append(weekly_table)

    # Add the hours per day included in this timesheet
    if daily:
        daily_data = [["Hours per day", ""]]
        daily_data += daily_table_data(daily)

        # Shrink the rows if needed, so the list fits on the first page:
        # the frame's height less its padding and the titles above
        available = pdf.height - 12 - 1
        for element in elements:
            available -= element.wrap(pdf.width, pdf.height)[1]
            available -= element.getSpaceBefore() + element.getSpaceAfter()
        row_heights = [21] + [18] * (len(daily_data) - 1)
        scale = min(1, available / sum(row_heights))

        daily_table = Table(daily_data, rowHeights=[h * scale for h in row_heights])
        daily_table.setStyle(
            TableStyle(
                [
                    ("SPAN", (0, 0), (-1, 0)),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.grey),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
                    ("FONTNAME", (0, 0), (-1, 1), "Helvetica-Bold"),
                    ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                    ("ALIGN", (1, 1), (1, -1), "RIGHT"),
                    ("FONTSIZE", (0, 0), (-1, -1), min(10, 18 * scale - 3)),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                    ("BACKGROUND", (0, 1), (-1, -1), colors.beige),
                    ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                    ("BOX", (0, 0), (-1, -1), 1, colors.black),
                    ("LINEBELOW", (0, 0), (-1, 1), 1, colors.black),
                    ("LINEABOVE", (0, -1), (-1, -1), 1, colors.black),
                ]
            )
        )
        summaries.append(daily_table)

    if len(summaries) > 1:
        # Side by side, so both fit on the first page
        gap = 16
        widths = [summary.wrap(pdf.width, pdf.height)[0] + gap for summary in summaries]
        summary_table = Table([summaries], colWidths=widths)
        summary_table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), gap / 2),
                    ("RIGHTPADDING", (0, 0), (-1, -1), gap / 2),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]
            )
        )
        summaries = [summary_table]
    for summary in summaries:
        elements.append(summary)
        elements.append(Spacer(1, 16))

    # Add the key
    if key:
        key_data = [["Key", ""]] + [[code, desc] for code, desc in key.items()]
        key_table = Table(key_data)
        key_table.setStyle(
            TableStyle(
                [
                    ("SPAN", (0, 0), (-1, 0)),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.grey),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("ALIGN", (0, 0), (-1, 0), "CENTER"),
                    ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
                    ("BACKGROUND", (0, 1), (-1, -1), colors.beige),
                    ("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"),
                    ("BOX", (0, 0), (-1, -1), 1, colors.black),
                    ("LINEBELOW", (0, 0), (-1, 0), 1, colors.black),
                ]
            )
        )
        # Don't split the key over a page break
        elements.append(KeepTogether(key_table))
        elements.append(Spacer(1, 16))

    # Add the table to the elements
    elements.append(pdf_table)

    # Build the PDF
    pdf.build(elements)
    print(f"PDF report saved to {filename}")


def main() -> None:
    config_parser = argparse.ArgumentParser(add_help=False)
    config_parser.add_argument(
        "--config",
        default=".timesheet.toml",
        help="TOML file to read option defaults from",
    )
    config_args, _ = config_parser.parse_known_args()

    parser = argparse.ArgumentParser(
        description="Read in a CSV file and produce a report showing daily reports",
        parents=[config_parser],
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.color = True
    parser.add_argument("filename", help="CSV file to read")
    parser.add_argument("-n", "--name", default="Hugo van Kemenade", help="Your name")
    parser.add_argument(
        "--html",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Output the report in HTML format",
    )
    parser.add_argument(
        "--pdf",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Output the report in PDF format",
    )
    parser.add_argument(
        "--hours-per-week",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Show a table of hours per week",
    )
    parser.add_argument(
        "--hours-per-day",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Show a table of hours per day",
    )
    parser.add_argument(
        "--no-project",
        action="store_true",
        help="Hide the project column",
    )
    parser.add_argument(
        "--linkify-github-refs",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Link GitHub references like 'org/repo#123' in the PDF",
    )
    config = read_config(config_args.config)
    key = config.pop("key", {})
    parser.set_defaults(**config)
    args = parser.parse_args()

    data = read_csv(args.filename)

    # Report only the month named in the filename, warning about the rest
    month = month_range(Path(args.filename))
    if month:
        data, outside = split_by_period(data, *month)
        if outside:
            print(
                f"Warning: ignoring {len(outside)} "
                f"{'entry' if len(outside) == 1 else 'entries'} outside "
                f"{month[0]:%B %Y} in {args.filename}:",
                file=sys.stderr,
            )
            for row in outside:
                print(
                    f"  {row['Start date']}  {row['Duration']:>8}  "
                    f"{row['Description']}",
                    file=sys.stderr,
                )

    dates = [dt.date.fromisoformat(row["Start date"]) for row in data]
    period = month or ((min(dates), max(dates)) if dates else None)
    daily = day_minutes(data)
    weekly = week_minutes(data)

    # Group each day by client, project, and task,
    # and show the total duration for each task.
    grouped = defaultdict(
        lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(dt.timedelta)))
    )
    for row in data:
        start_date = dt.date.fromisoformat(row["Start date"])
        task = row["Description"]
        duration = parse_duration(row["Duration"])
        grouped[start_date][row["Client"]][row["Project"]][task] += duration

    table = PrettyTable()
    table.set_style(PrettyTableStyle.SINGLE_BORDER)
    table.field_names = ["Date", "Project", "Area", "Task", "hh:mm"]

    total_minutes = 0
    for start_date, clients in sorted(grouped.items()):
        date = start_date.strftime("%Y-%m-%d")
        for client, projects in sorted(clients.items(), key=lambda x: x[0].lower()):
            for project, tasks in sorted(projects.items(), key=lambda x: x[0].lower()):
                for task, duration in sorted(tasks.items(), key=lambda x: x[0].lower()):
                    table.add_row(
                        [
                            date,
                            client,
                            project,
                            task,
                            format_duration(duration),
                        ]
                    )
                    total_minutes += round_minutes(duration)
                    date = ""
        table.add_divider()

    # Add total row
    table.add_row(
        ["Total", "", "", "", format_duration(dt.timedelta(minutes=total_minutes))]
    )
    table.add_row(["", "", "", "", f"{total_minutes / 60:.2f}"])

    # All tables sum the same rounded task rows, so their totals must agree
    weekly_total = sum(weekly.values())
    if weekly_total != total_minutes:
        msg = (
            f"Hours per week total {format_hhmm(weekly_total)} does not match "
            f"task table total {format_hhmm(total_minutes)}"
        )
        raise ValueError(msg)

    if args.no_project:
        table.del_column("Project")

    show_daily = args.hours_per_day and daily
    show_weekly = args.hours_per_week and weekly and period

    if args.html:
        if show_weekly:
            print(make_weekly_table(weekly, *period).get_html_string())
        if show_daily:
            print(make_daily_table(daily).get_html_string())
        if key:
            print(make_key_table(key).get_html_string())
        print(table.get_html_string())
    elif args.pdf:
        create_pdf(
            table,
            None,
            args.name,
            key,
            args.linkify_github_refs,
            weekly=weekly if show_weekly else None,
            period=period,
            daily=daily if show_daily else None,
        )
    else:
        if show_weekly:
            print(make_weekly_table(weekly, *period))
            print()
        if show_daily:
            print(make_daily_table(daily))
            print()
        if key:
            print(make_key_table(key))
            print()
        print(table)


if __name__ == "__main__":
    main()
