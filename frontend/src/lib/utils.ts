import { type ClassValue, clsx } from "clsx"
import { twMerge } from "tailwind-merge"

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

/** All frontend timestamps display in Eastern Time. */
const DISPLAY_TZ = 'America/New_York';

/**
 * Parse a backend timestamp. The API stores and returns UTC without a "Z"
 * ("2026-12-18T01:30:00"), which `new Date()` would read as browser-local time,
 * shifting every displayed time by the browser's UTC offset.
 */
export function parseTimestamp(isoString: string): Date {
  const naiveDateTime = /T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(isoString);
  return new Date(naiveDateTime ? `${isoString}Z` : isoString);
}

/** Format as "Mar 18, 1:32 PM" in ET. */
export function formatDateTime(isoString: string | null): string {
  if (!isoString) return '--';
  return parseTimestamp(isoString).toLocaleString('en-US', {
    timeZone: DISPLAY_TZ,
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
    hour12: true,
  });
}

/** Format as "Mar 18" in ET. */
export function formatDateShort(isoString: string): string {
  return parseTimestamp(isoString).toLocaleDateString('en-US', {
    timeZone: DISPLAY_TZ,
    month: 'short',
    day: 'numeric',
  });
}

/** Format as "3/18/2026" in ET. */
export function formatDateLocal(isoString: string): string {
  return parseTimestamp(isoString).toLocaleDateString('en-US', {
    timeZone: DISPLAY_TZ,
  });
}

/** Format with weekday: "Tue, Mar 18, 1:32 PM" in ET. */
export function formatDateTimeFull(isoString: string): string {
  return parseTimestamp(isoString).toLocaleDateString('en-US', {
    timeZone: DISPLAY_TZ,
    weekday: 'short',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}
