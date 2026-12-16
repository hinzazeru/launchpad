import { useCallback, useEffect, useMemo, useState } from 'react';
import { ChevronLeft, ChevronRight, ExternalLink, Loader2, MapPin, Target, CheckCircle } from 'lucide-react';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Progress } from '@/components/ui/progress';
import { useToastActions } from '@/components/ui/toast';
import { cn } from '@/lib/utils';
import {
  type CalibrationLabel,
  type CalibrationReason,
  type LocationFit,
  useCalibrationItems,
  useCreateCalibrationSample,
  useSetCalibrationLabel,
} from '@/services/api';

/**
 * Rate a fixed sample of matched jobs, one at a time, with the match score
 * hidden. The ratings are the ground truth for the matching rubric
 * (tasks/tasks-matching-rubric.md, Phase A); showing the score would anchor
 * them to it.
 *
 * The role and its location are rated separately: the rubric scores location
 * in code and the role with the model, so one combined "skip" for a great role
 * in the wrong city would blame the wrong part. The optional reasons mirror the
 * rubric's categories, so each one checks a single category's score.
 */

const LABELS: { value: CalibrationLabel; text: string; hint: string; key: string; tone: string }[] = [
  { value: 'strong_apply', text: 'Strong apply', hint: 'Apply today', key: '1', tone: 'border-emerald-500 bg-emerald-500/15 text-emerald-600 dark:text-emerald-400' },
  { value: 'apply', text: 'Apply', hint: 'Worth applying', key: '2', tone: 'border-sky-500 bg-sky-500/15 text-sky-600 dark:text-sky-400' },
  { value: 'maybe', text: 'Maybe', hint: 'Only if little else', key: '3', tone: 'border-amber-500 bg-amber-500/15 text-amber-600 dark:text-amber-400' },
  { value: 'skip', text: 'Skip', hint: 'Not for me', key: '4', tone: 'border-rose-500 bg-rose-500/15 text-rose-600 dark:text-rose-400' },
];

const REASONS: { value: CalibrationReason; text: string; key: string }[] = [
  { value: 'wrong_domain', text: 'Wrong domain', key: 'd' },
  { value: 'too_junior', text: 'Too junior', key: 'j' },
  { value: 'too_senior', text: 'Too senior', key: 's' },
  { value: 'wrong_pm_type', text: 'Wrong kind of PM', key: 'k' },
  { value: 'unmet_requirements', text: "Requirements I don't meet", key: 'r' },
  { value: 'company', text: 'Company', key: 'c' },
  { value: 'pay', text: 'Pay', key: 'p' },
  { value: 'contract', text: 'Contract / agency', key: 't' },
];

const LOCATIONS: { value: LocationFit; text: string; key: string; tone: string }[] = [
  { value: 'ok', text: 'Location OK', key: 'o', tone: 'border-emerald-500 bg-emerald-500/15 text-emerald-600 dark:text-emerald-400' },
  { value: 'not_ok', text: 'Location not OK', key: 'x', tone: 'border-rose-500 bg-rose-500/15 text-rose-600 dark:text-rose-400' },
];

export function Calibrate() {
  const toast = useToastActions();
  const { data, isLoading, error } = useCalibrationItems();
  const createSample = useCreateCalibrationSample();
  const setLabel = useSetCalibrationLabel();

  const items = useMemo(() => data?.items ?? [], [data]);
  // Until the user navigates, sit on the first unrated job.
  const [chosenIndex, setIndex] = useState<number | null>(null);
  const index = useMemo(() => {
    if (!items.length) return null;
    if (chosenIndex !== null) return Math.min(chosenIndex, items.length - 1);
    const firstUnrated = items.findIndex((i) => !i.label);
    return firstUnrated === -1 ? 0 : firstUnrated;
  }, [items, chosenIndex]);

  const current = index !== null ? items[index] : undefined;
  // Drafts are keyed by item, not job: a repeat is the same job a second time.
  // Unsaved note text per item; falls back to the saved note.
  const [draftNotes, setDraftNotes] = useState<Record<string, string>>({});
  const note = current ? draftNotes[current.key] ?? current.note ?? '' : '';
  const setNote = (value: string) =>
    current && setDraftNotes((d) => ({ ...d, [current.key]: value }));

  // Location and reasons chosen before the role is rated are held per item
  // until the rating saves them. On an already-rated item they save straight away.
  const [draftLocations, setDraftLocations] = useState<Record<string, LocationFit | null>>({});
  const draftLocation = current ? draftLocations[current.key] : undefined;
  const locationFit = draftLocation !== undefined ? draftLocation : current?.location_fit ?? null;
  const [draftReasons, setDraftReasons] = useState<Record<string, CalibrationReason[]>>({});
  const draftReason = current ? draftReasons[current.key] : undefined;
  const reasons = useMemo(() => draftReason ?? current?.reasons ?? [], [draftReason, current]);

  const nextUnrated = useCallback(
    (from: number) => {
      for (let step = 1; step <= items.length; step++) {
        const i = (from + step) % items.length;
        if (!items[i].label) return i;
      }
      return Math.min(from + 1, items.length - 1);
    },
    [items]
  );

  const rate = useCallback(
    (label: CalibrationLabel) => {
      if (!current || index === null) return;
      setLabel.mutate(
        { item: current, label, note, locationFit: draftLocation, reasons: draftReason },
        { onError: (e) => toast.error('Not saved', e instanceof Error ? e.message : 'Rating failed') }
      );
      setIndex(nextUnrated(index));
    },
    [current, index, note, draftLocation, draftReason, nextUnrated, setLabel, toast]
  );

  const chooseLocation = useCallback(
    (fit: LocationFit) => {
      if (!current) return;
      const next = locationFit === fit ? null : fit;  // pressing it again clears
      setDraftLocations((d) => ({ ...d, [current.key]: next }));
      if (current.label) {
        setLabel.mutate(
          { item: current, label: current.label, note, locationFit: next },
          { onError: (e) => toast.error('Not saved', e instanceof Error ? e.message : 'Location failed') }
        );
      }
    },
    [current, locationFit, note, setLabel, toast]
  );

  const toggleReason = useCallback(
    (reason: CalibrationReason) => {
      if (!current) return;
      const next = reasons.includes(reason) ? reasons.filter((r) => r !== reason) : [...reasons, reason];
      setDraftReasons((d) => ({ ...d, [current.key]: next }));
      if (current.label) {
        setLabel.mutate(
          { item: current, label: current.label, note, reasons: next },
          { onError: (e) => toast.error('Not saved', e instanceof Error ? e.message : 'Reason failed') }
        );
      }
    },
    [current, reasons, note, setLabel, toast]
  );

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLTextAreaElement || e.metaKey || e.ctrlKey || e.altKey) return;
      const choice = LABELS.find((l) => l.key === e.key);
      const place = LOCATIONS.find((l) => l.key === e.key.toLowerCase());
      const reason = REASONS.find((r) => r.key === e.key.toLowerCase());
      if (choice) rate(choice.value);
      else if (place) chooseLocation(place.value);
      else if (reason) toggleReason(reason.value);
      else if (e.key === 'ArrowLeft' && index !== null) setIndex(Math.max(0, index - 1));
      else if (e.key === 'ArrowRight' && index !== null) setIndex(Math.min(items.length - 1, index + 1));
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [rate, chooseLocation, toggleReason, index, items.length]);

  const header = (
    <div className="space-y-1">
      <h1 className="text-3xl font-bold tracking-tight flex items-center gap-2">
        <Target className="h-7 w-7" /> Calibrate matching
      </h1>
      <p className="text-muted-foreground">
        Rate each role as if its location suited you, then say separately whether the location
        does. Scores are hidden on purpose, so your ratings stay independent of them. These
        ratings decide whether the new matching rubric ships.
      </p>
    </div>
  );

  if (isLoading) {
    return <div className="space-y-6">{header}<Loader2 className="h-6 w-6 animate-spin text-muted-foreground" /></div>;
  }
  if (error) {
    return <div className="space-y-6">{header}<p className="text-destructive">Couldn&apos;t load the sample: {String(error)}</p></div>;
  }

  if (!items.length) {
    return (
      <div className="space-y-6">
        {header}
        <Card>
          <CardHeader>
            <CardTitle>No sample yet</CardTitle>
            <CardDescription>
              Draws 60 matched PM jobs from the last 180 days, spread evenly across high, middle and
              low scores, one per company. About 30 minutes to rate.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Button
              onClick={() =>
                createSample.mutate(undefined, {
                  onError: (e) => toast.error('Could not draw a sample', e instanceof Error ? e.message : ''),
                })
              }
              disabled={createSample.isPending}
            >
              {createSample.isPending && <Loader2 className="animate-spin" />}
              Draw sample
            </Button>
          </CardContent>
        </Card>
      </div>
    );
  }

  const rated = data?.rated ?? 0;
  const done = rated === items.length;

  return (
    <div className="space-y-6 max-w-3xl">
      {header}

      <div className="space-y-2">
        <div className="flex justify-between text-sm text-muted-foreground">
          <span>{rated} of {items.length} rated</span>
          {index !== null && <span>Job {index + 1} of {items.length}</span>}
        </div>
        <Progress value={(rated / items.length) * 100} />
      </div>

      {done && (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3 text-sm">
          <CheckCircle className="h-4 w-4 text-emerald-500" />
          <span className="flex-1">All {items.length} rated. You can still revisit and change any of them.</span>
          <Button
            size="sm"
            variant="outline"
            disabled={createSample.isPending}
            onClick={() =>
              createSample.mutate(true, {
                onSuccess: (r) => {
                  setIndex(null);  // jump to the first new job
                  toast.success('Added more jobs', `${r.total} jobs from companies not yet in the sample`);
                },
                onError: (e) => toast.error('Could not add jobs', e instanceof Error ? e.message : ''),
              })
            }
          >
            {createSample.isPending && <Loader2 className="animate-spin" />}
            Rate 60 more
          </Button>
        </div>
      )}

      {current && (
        <Card>
          <CardHeader>
            <CardTitle className="text-xl">{current.title}</CardTitle>
            <CardDescription className="text-base">
              {current.company}
              {current.location && <> · {current.location}</>}
              {current.salary && <> · {current.salary}</>}
              {current.posting_date && <> · posted {new Date(current.posting_date).toLocaleDateString()}</>}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-5">
            {current.summary ? (
              <p className="text-sm leading-relaxed whitespace-pre-line">{current.summary}</p>
            ) : (
              <p className="text-sm text-muted-foreground">No summary for this posting. Open it to read the full description.</p>
            )}
            {current.url && (
              <a href={current.url} target="_blank" rel="noopener noreferrer"
                 className="inline-flex items-center gap-1 text-sm text-primary hover:underline">
                Open the posting <ExternalLink className="h-3.5 w-3.5" />
              </a>
            )}

            <div className="space-y-2">
              <p className="text-sm font-medium flex items-center gap-1.5">
                <MapPin className="h-4 w-4" /> Does the location work for you?
              </p>
              <div className="grid grid-cols-2 gap-2">
                {LOCATIONS.map((l) => (
                  <button
                    key={l.value}
                    onClick={() => chooseLocation(l.value)}
                    className={cn(
                      'rounded-lg border px-3 py-2 text-left text-sm font-medium transition-colors',
                      locationFit === l.value ? l.tone : 'border-border hover:bg-muted'
                    )}
                  >
                    <span className="mr-1.5 hidden sm:inline text-xs text-muted-foreground uppercase">{l.key}</span>
                    {l.text}
                  </button>
                ))}
              </div>
            </div>

            <div className="space-y-2">
              <p className="text-sm font-medium">
                What held it back?{' '}
                <span className="font-normal text-muted-foreground">Optional, pick any. Skip for a strong apply.</span>
              </p>
              <div className="flex flex-wrap gap-2">
                {REASONS.map((r) => (
                  <button
                    key={r.value}
                    onClick={() => toggleReason(r.value)}
                    aria-pressed={reasons.includes(r.value)}
                    className={cn(
                      'rounded-full border px-3 py-1 text-sm transition-colors',
                      reasons.includes(r.value)
                        ? 'border-violet-500 bg-violet-500/15 text-violet-600 dark:text-violet-400'
                        : 'border-border hover:bg-muted'
                    )}
                  >
                    <span className="mr-1.5 hidden sm:inline text-xs text-muted-foreground uppercase">{r.key}</span>
                    {r.text}
                  </button>
                ))}
              </div>
            </div>

            <p className="text-sm font-medium">How good is the role, if the location worked?</p>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 !mt-2">
              {LABELS.map((l) => (
                <button
                  key={l.value}
                  onClick={() => rate(l.value)}
                  className={cn(
                    'rounded-lg border px-3 py-2 text-left transition-colors',
                    current.label === l.value ? l.tone : 'border-border hover:bg-muted'
                  )}
                >
                  <div className="text-sm font-medium">
                    <span className="mr-1.5 hidden sm:inline text-xs text-muted-foreground">{l.key}</span>
                    {l.text}
                  </div>
                  <div className="text-xs text-muted-foreground">{l.hint}</div>
                </button>
              ))}
            </div>

            <textarea
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="Optional: why? (e.g. wrong domain, too junior, great team)"
              rows={2}
              maxLength={1000}
              className="w-full rounded-md border border-input bg-background px-3 py-2 text-sm"
            />

            <div className="flex items-center justify-between">
              <Button variant="ghost" size="sm" disabled={!index} onClick={() => index && setIndex(index - 1)}>
                <ChevronLeft /> Previous
              </Button>
              {current.label && (
                <Button variant="ghost" size="sm"
                        onClick={() => {
                          setDraftLocations((d) => ({ ...d, [current.key]: null }));
                          setDraftReasons((d) => ({ ...d, [current.key]: [] }));
                          setLabel.mutate({ item: current, label: null });
                        }}>
                  Clear rating
                </Button>
              )}
              <Button variant="ghost" size="sm" disabled={index === items.length - 1}
                      onClick={() => index !== null && setIndex(index + 1)}>
                Next <ChevronRight />
              </Button>
            </div>
            <p className="hidden sm:block text-xs text-muted-foreground">
              Keys: O / X for location, the letters shown for reasons, then 1–4 to rate the role
              (moves to the next unrated job), ← → to move.
            </p>
          </CardContent>
        </Card>
      )}
    </div>
  );
}
