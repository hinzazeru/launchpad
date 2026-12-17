import { Ban, MapPin } from 'lucide-react';
import { cn } from '@/lib/utils';
import type { JobRubric } from '@/services/api';

/**
 * How the matching rubric reached a match's score: each category's label, its
 * points out of the maximum, and the line of the posting it rests on. The
 * model chose the labels; the points and the total are computed in code
 * (src/matching/rubric.py), so this is the whole explanation, not a summary.
 */

const CATEGORIES: { key: string; label: string }[] = [
  { key: 'domain', label: 'Domain' },
  { key: 'level', label: 'Level' },
  { key: 'requirements', label: 'Requirements' },
  { key: 'pm_type', label: 'Kind of PM' },
  { key: 'company_stage', label: 'Company' },
  { key: 'pay', label: 'Pay' },
  { key: 'location', label: 'Location' },
];

const GRADES: Record<JobRubric['grade'], { text: string; tone: string }> = {
  strong_apply: { text: 'Strong apply', tone: 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border-emerald-500/40' },
  apply: { text: 'Apply', tone: 'bg-sky-500/15 text-sky-600 dark:text-sky-400 border-sky-500/40' },
  maybe: { text: 'Maybe', tone: 'bg-amber-500/15 text-amber-600 dark:text-amber-400 border-amber-500/40' },
  skip: { text: 'Skip', tone: 'bg-rose-500/15 text-rose-600 dark:text-rose-400 border-rose-500/40' },
};

const GATES: Record<string, { text: string; icon: typeof Ban }> = {
  location: { text: 'US on-site or hybrid: excluded from alerts', icon: MapPin },
  contract: { text: 'Contract role: excluded from alerts', icon: Ban },
};

function humanize(anchor?: string) {
  if (!anchor) return '-';
  const text = anchor.replace(/_/g, ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function barTone(share: number) {
  if (share >= 0.8) return 'bg-emerald-500';
  if (share >= 0.5) return 'bg-amber-500';
  return 'bg-rose-500';
}

export function RubricBreakdown({ rubric }: { rubric: JobRubric }) {
  const grade = GRADES[rubric.grade] ?? GRADES.skip;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className={cn('rounded-full border px-2.5 py-0.5 text-xs font-semibold', grade.tone)}>
          {grade.text}
        </span>
        <span className="text-xs text-muted-foreground">
          Rubric {Math.round(rubric.total)} · role alone {Math.round(rubric.role_score)}
        </span>
      </div>

      {rubric.gates.map((g) => {
        const gate = GATES[g];
        if (!gate) return null;
        const Icon = gate.icon;
        return (
          <p key={g} className="flex items-center gap-1.5 text-xs text-rose-600 dark:text-rose-400">
            <Icon className="h-3.5 w-3.5" /> {gate.text}
          </p>
        );
      })}

      <ul className="space-y-2">
        {CATEGORIES.filter((c) => rubric.anchors[c.key] !== undefined).map((c) => {
          const points = rubric.points[c.key] ?? 0;
          const max = rubric.max_points[c.key] || 1;
          const share = points / max;
          return (
            <li key={c.key} className="grid grid-cols-[6.5rem_1fr] gap-x-3 gap-y-1 text-sm sm:grid-cols-[6.5rem_7rem_1fr]">
              <span className="text-muted-foreground">{c.label}</span>
              <span className="flex items-center gap-2">
                <span className="font-medium">{humanize(rubric.anchors[c.key])}</span>
                <span className="text-xs tabular-nums text-muted-foreground">{points}/{max}</span>
              </span>
              <span className="col-span-2 flex flex-col gap-1 sm:col-span-1">
                <span className="h-1.5 w-full max-w-40 overflow-hidden rounded-full bg-muted">
                  <span className={cn('block h-full rounded-full', barTone(share))} style={{ width: `${share * 100}%` }} />
                </span>
                {rubric.evidence[c.key] && (
                  <span className="text-xs text-muted-foreground">{rubric.evidence[c.key]}</span>
                )}
              </span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
