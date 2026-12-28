// Journal stores UTC. The page displays Africa/Kampala (UTC+3, no DST) regardless of the Mac's own zone.
const kampala = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Africa/Kampala", day: "2-digit", month: "short", year: "numeric",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
const utcFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  day: "2-digit", month: "short",
});

function ms(d: Date) { return String(d.getUTCMilliseconds()).padStart(3, "0"); }

export function kampalaTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return `${kampala.format(d)}.${ms(d)}`;
}
export function utcTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return `${utcFmt.format(d)}.${ms(d)}Z`;
}
export function fmtAge(s: number | null | undefined): string {
  if (s === null || s === undefined) return "—";
  if (s < 0) return `${s.toFixed(1)} s (clock ahead)`;
  if (s < 60) return `${s.toFixed(1)} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${Math.floor(s % 60)} s`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
  return `${Math.floor(s / 86400)} d ${Math.floor((s % 86400) / 3600)} h`;
}
