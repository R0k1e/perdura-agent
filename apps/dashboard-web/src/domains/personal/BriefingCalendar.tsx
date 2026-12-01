import { Cluster, Grid, Row } from "@/primitives/StyleUtilities";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { CalendarBlank, CaretLeft, CaretRight } from "@phosphor-icons/react";
import { getLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";
import { civilDate, shiftCivilDate } from "@/primitives/timeFormat";

export type DateRange = Readonly<{ from: string; through: string }>;
/** Noon UTC, so a civil date's weekday and month never move with the browser zone. */
const parse = (value: string) => new Date(`${value}T12:00:00Z`);
const iso = (date: Date) => date.toISOString().slice(0, 10);
const monthOf = (value: string) => value.slice(0, 7) + "-01";

function shift(value: string, days: number): string {
  return shiftCivilDate(value, days);
}

/** A recorded instant's day in the selected display zone. */
export function briefingDate(at: number): string {
  return civilDate(at);
}

type CalendarProps = {
  // Null is no bound at all, which only a caller offering onClear can reach.
  value: DateRange | null;
  today: string;
  onChange: (value: DateRange) => void;
  onClear?: () => void;
  presetLabels?: boolean;
  recordedDays?: ReadonlySet<string>;
  onVisibleDays?: (firstDay: string) => void;
};

export function BriefingCalendar({ value, today, onChange, onClear, presetLabels = false, recordedDays, onVisibleDays }: CalendarProps) {
  const anchor = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const preset = !presetLabels || value === null ? null
    : value.from === today && value.through === today ? "today"
    : value.from === shift(today, -1) && value.through === value.from ? "yesterday"
    : value.from === shift(today, -6) && value.through === today ? "week"
    : null;
  const label = preset !== null ? t(`personal.briefing.${preset}`) : value === null ? t("personal.briefing.allDates") : value.from === value.through ? value.from : `${value.from} – ${value.through}`;
  const close = () => {
    setOpen(false);
    anchor.current?.focus();
  };
  return (
    <Row gap="normal" className="briefing-period-controls">
      <Button
        ref={anchor}
        className="briefing-date-trigger"
        variant="secondary"
        aria-label={`${t("personal.briefing.period")}: ${label}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen(current => !current)}
      >
        <CalendarBlank size={18} aria-hidden="true" />
        <span>{label}</span>
      </Button>
      <AnchoredPopover
        anchorRef={anchor}
        open={open}
        onDismiss={close}
        placement="bottom-end"
        matchAnchorWidth={false}
        maxHeight={560}
        role="dialog"
        aria-label={t("personal.briefing.period")}
        className="briefing-calendar-popover"
      >
        {open ? <CalendarPanel value={value ?? { from: today, through: today }} today={today} recordedDays={recordedDays} onVisibleDays={onVisibleDays} onApply={range => { onChange(range); close(); }} onClear={onClear === undefined ? undefined : () => { onClear(); close(); }} /> : null}
      </AnchoredPopover>
    </Row>
  );
}

function CalendarPanel({ value, today, onApply, onClear, recordedDays, onVisibleDays }: {
  value: DateRange;
  today: string;
  onApply: (range: DateRange) => void;
  onClear?: () => void;
  recordedDays?: ReadonlySet<string>;
  onVisibleDays?: (firstDay: string) => void;
}) {
  const [range, setRange] = useState(value);
  const [mode, setMode] = useState(value.from === value.through ? "day" : "range");
  const [month, setMonth] = useState(monthOf(value.from));
  const [start, setStart] = useState<string | null>(null);
  const [focused, setFocused] = useState(value.from);
  const focusDay = useRef(true);
  const panel = useRef<HTMLDivElement>(null);
  const locale = getLocale();
  const monthDate = parse(month);
  const first = shift(month, -((monthDate.getUTCDay() + 6) % 7));
  useEffect(() => { onVisibleDays?.(first); }, [first, onVisibleDays]);
  const dates = Array.from({ length: 42 }, (_, index) => shift(first, index));
  const previous = new Date(monthDate);
  previous.setUTCMonth(previous.getUTCMonth() - 1);
  const next = new Date(monthDate);
  next.setUTCMonth(next.getUTCMonth() + 1);

  useEffect(() => {
    const content = panel.current;
    const surface = content?.parentElement;
    if (content === null || surface === null || surface === undefined) return;
    if (focusDay.current) {
      content.querySelector<HTMLButtonElement>(`[data-date="${focused}"]`)?.focus({ preventScroll: true });
      focusDay.current = false;
    }
    const revealFocus = () => {
      const active = document.activeElement;
      if (!(active instanceof HTMLElement) || !content.contains(active) || !active.hasAttribute("data-date")) return;
      const control = active.getBoundingClientRect();
      const viewport = surface.getBoundingClientRect();
      if (control.bottom > viewport.bottom) surface.scrollTop += control.bottom - viewport.bottom + 8;
      else if (control.top < viewport.top) surface.scrollTop -= viewport.top - control.top + 8;
    };
    revealFocus();
    const observer = new ResizeObserver(revealFocus);
    observer.observe(surface);
    return () => observer.disconnect();
  }, [focused, month]);

  const changeMonth = (date: Date) => {
    const firstDay = iso(date);
    setMonth(firstDay);
    setFocused(firstDay);
  };
  const select = (date: string) => {
    setFocused(date);
    if (mode === "day") {
      setRange({ from: date, through: date });
      return;
    }
    if (start === null) {
      setStart(date);
      setRange({ from: date, through: date });
    } else {
      setRange({ from: date < start ? date : start, through: date < start ? start : date });
      setStart(null);
    }
  };
  const move = (event: KeyboardEvent<HTMLButtonElement>, date: string) => {
    const weekday = (parse(date).getUTCDay() + 6) % 7;
    const delta: Record<string, number> = {
      ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7, Home: -weekday, End: 6 - weekday,
    };
    if (!(event.key in delta)) return;
    event.preventDefault();
    const destination = shift(date, delta[event.key]);
    if (destination < "1970-01-01" || destination > today) return;
    focusDay.current = true;
    setMonth(monthOf(destination));
    setFocused(destination);
  };
  const selection = start !== null
    ? t("personal.briefing.selectEndDate")
    : range.from === range.through ? range.from : `${range.from} – ${range.through}`;

  return (
    <Grid columns="implicit" gap="normal" ref={panel} className="briefing-calendar">
      <Row gap="tight" className="briefing-calendar-presets">
        {([
          ["today", today], ["yesterday", shift(today, -1)], ["week", shift(today, -6)],
        ] as const).map(([preset, from]) => (
          <Button
            key={preset}
            variant="ghost"
            size="sm"
            onClick={() => onApply({ from, through: preset === "yesterday" ? from : today })}
          >
            {t(`personal.briefing.${preset}`)}
          </Button>
        ))}
        {onClear === undefined ? null : <Button variant="ghost" size="sm" onClick={onClear}>{t("personal.briefing.allDates")}</Button>}
      </Row>
      <Row gap="tight" className="briefing-calendar-mode" role="group" aria-label={t("personal.briefing.selectionMode")}>
        {(["day", "range"] as const).map(option => (
          <Button
            key={option}
            variant="ghost"
            size="sm"
            aria-pressed={mode === option}
            onClick={() => {
              setMode(option);
              setStart(null);
              if (option === "day") setRange(current => ({ from: current.from, through: current.from }));
            }}
          >
            {t(`personal.briefing.${option}`)}
          </Button>
        ))}
      </Row>
      <Cluster wrap="nowrap" justify="space-between" gap="tight" className="briefing-calendar-month">
        <Button variant="icon" aria-label={t("personal.briefing.previousMonth")} disabled={month <= "1970-01-01"} onClick={() => changeMonth(previous)}>
          <CaretLeft aria-hidden="true" size={18} />
        </Button>
        <strong aria-live="polite">{new Intl.DateTimeFormat(locale, { year: "numeric", month: "long", timeZone: "UTC" }).format(monthDate)}</strong>
        <Button variant="icon" aria-label={t("personal.briefing.nextMonth")} disabled={month >= monthOf(today)} onClick={() => changeMonth(next)}>
          <CaretRight aria-hidden="true" size={18} />
        </Button>
      </Cluster>
      <Grid columns="implicit" className="briefing-calendar-weekdays" aria-hidden="true">
        {Array.from({ length: 7 }, (_, index) => (
          <span key={index}>{new Intl.DateTimeFormat(locale, { weekday: "narrow", timeZone: "UTC" }).format(parse(shift("2024-01-01", index)))}</span>
        ))}
      </Grid>
      <Grid columns="implicit" className="briefing-calendar-days" role="group" aria-label={t("personal.briefing.selectDates")}>
        {dates.map(date => (
          <Button
            key={date}
            variant="ghost"
            className="briefing-calendar-day"
            data-date={date}
            data-has-records={recordedDays?.has(date) || undefined}
            data-outside={monthOf(date) !== month}
            data-in-range={date >= range.from && date <= range.through}
            aria-pressed={date === range.from || date === range.through}
            aria-label={[new Intl.DateTimeFormat(locale, { dateStyle: "full", timeZone: "UTC" }).format(parse(date)), ...(recordedDays?.has(date) ? [t("personal.receiptPeriod.hasRecords")] : [])].join(" · ")}
            tabIndex={date === focused ? 0 : -1}
            disabled={date > today || date < "1970-01-01"}
            onKeyDown={event => move(event, date)}
            onClick={() => select(date)}
          >
            {parse(date).getUTCDate()}
          </Button>
        ))}
      </Grid>
      <footer>
        <span aria-live="polite">{selection}</span>
        <Button variant="primary" size="sm" disabled={start !== null} onClick={() => onApply(range)}>
          {t("personal.briefing.applyDates")}
        </Button>
      </footer>
    </Grid>
  );
}
