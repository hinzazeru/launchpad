/**
 * TargetCompanies - the list of companies whose own careers boards are watched
 * for new Product roles. Paste a careers URL to add one: the backend works out
 * which board it is and previews what's open, so a wrong-company board (Wise's
 * Greenhouse name belongs to someone else) is visible before saving.
 */

import { useState } from 'react';
import { motion } from 'framer-motion';
import {
  Building2,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  Loader2,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  AlertCircle,
  CheckCircle2,
} from 'lucide-react';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Input } from '@/components/ui/input';
import { useToastActions } from '@/components/ui/toast';
import {
  useTargets,
  useTargetPostings,
  useDetectTarget,
  useCreateTarget,
  useUpdateTarget,
  useDeleteTarget,
  useCheckTargetsNow,
  useTargetSettings,
} from '@/services/api';
import type { TargetCompany, TargetDetectResult, TargetPosting, TargetSource } from '@/services/api';
import { cn, formatDateTime } from '@/lib/utils';

const SOURCE_LABELS: Record<TargetSource, string> = {
  greenhouse: 'Greenhouse',
  ashby: 'Ashby',
  smartrecruiters: 'SmartRecruiters',
  rippling: 'Rippling',
  brightdata: 'LinkedIn search',
};

const SOURCES = Object.keys(SOURCE_LABELS) as TargetSource[];

/** The board's own URL, to preview a board name typed in by hand. */
function boardUrl(source: TargetSource, board: string): string {
  const b = encodeURIComponent(board.trim());
  switch (source) {
    case 'greenhouse': return `https://job-boards.greenhouse.io/${b}`;
    case 'ashby': return `https://jobs.ashbyhq.com/${b}`;
    case 'smartrecruiters': return `https://jobs.smartrecruiters.com/${b}`;
    case 'rippling': return `https://ats.rippling.com/${b}/jobs`;
    default: return '';
  }
}

function titleCase(board: string): string {
  return board.replace(/[-_]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

// ---------------------------------------------------------------------------
// Add a company
// ---------------------------------------------------------------------------

function AddTarget() {
  const toast = useToastActions();
  const detect = useDetectTarget();
  const create = useCreateTarget();

  const [url, setUrl] = useState('');
  const [result, setResult] = useState<TargetDetectResult | null>(null);
  const [manual, setManual] = useState(false);
  const [source, setSource] = useState<TargetSource>('greenhouse');
  const [board, setBoard] = useState('');
  const [name, setName] = useState('');
  const [linkedinName, setLinkedinName] = useState('');

  const reset = () => {
    setUrl('');
    setResult(null);
    setManual(false);
    setBoard('');
    setName('');
    setLinkedinName('');
  };

  const changeUrl = (value: string) => {
    // A new URL means a new company: drop the previous preview and board
    setUrl(value);
    setResult(null);
    setManual(false);
    setBoard('');
    setName('');
  };

  const handleDetect = async () => {
    if (!url.trim()) return;
    try {
      const found = await detect.mutateAsync(url.trim());
      setResult(found);
      if (found.source && found.board) {
        setSource(found.source);
        setBoard(found.board);
        setName(titleCase(found.board));
        setManual(false);
      } else {
        // No readable board: the daily LinkedIn search is the usual fallback
        setSource('brightdata');
        setBoard('');
        setManual(true);
      }
    } catch (error) {
      setResult(null);
      toast.error("Couldn't check that URL", error instanceof Error ? error.message : 'Unknown error');
    }
  };

  // A board typed in by hand is previewed before it can be saved, so a typo or
  // another company's board shows up now rather than as a failed read later
  const handleCheckBoard = async () => {
    if (!board.trim() || source === 'brightdata') return;
    try {
      const found = await detect.mutateAsync(boardUrl(source, board));
      setResult(found);
      if (found.board && !name.trim()) setName(titleCase(found.board));
    } catch (error) {
      setResult(null);
      toast.error("Couldn't check that board", error instanceof Error ? error.message : 'Unknown error');
    }
  };

  const handleAdd = async () => {
    if (!name.trim() || !board.trim()) return;
    try {
      await create.mutateAsync({
        name: name.trim(),
        source,
        board: board.trim(),
        linkedin_name: linkedinName.trim() || null,
        careers_url: url.trim() || null,
      });
      toast.success('Added', `${name.trim()} will be checked on the next run`);
      reset();
    } catch (error) {
      toast.error("Couldn't add it", error instanceof Error ? error.message : 'Unknown error');
    }
  };

  const previewed = !!result && result.source === source && !result.error
    && (result.board ?? '').toLowerCase() === board.trim().toLowerCase();
  const ready = !!name.trim() && !!board.trim() && (source === 'brightdata' || previewed);

  return (
    <Card className="border-border/50">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Plus className="w-5 h-5 text-primary" />
          Add a company
        </CardTitle>
        <CardDescription>
          Paste the company's careers page. Greenhouse, Ashby, SmartRecruiters and Rippling boards are read for free;
          anything else can be a daily LinkedIn search for the company instead.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <form
          className="flex flex-col sm:flex-row gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            handleDetect();
          }}
        >
          <Input
            value={url}
            onChange={(e) => changeUrl(e.target.value)}
            placeholder="https://jobs.ashbyhq.com/wealthsimple"
            aria-label="Careers page URL"
            className="flex-1"
          />
          <Button type="submit" variant="outline" disabled={!url.trim() || detect.isPending}>
            {detect.isPending ? <Loader2 className="w-4 h-4 mr-2 animate-spin" /> : <Search className="w-4 h-4 mr-2" />}
            Check
          </Button>
        </form>

        {result && <DetectPreview result={result} />}

        {(result || manual) && (
          <div className="space-y-3 rounded-lg border border-border/50 p-4">
            {manual ? (
              <div className="grid gap-3 sm:grid-cols-2">
                <label className="space-y-1 text-sm">
                  <span className="text-muted-foreground">Source</span>
                  <select
                    value={source}
                    onChange={(e) => setSource(e.target.value as TargetSource)}
                    className="flex h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
                  >
                    {SOURCES.map((s) => (
                      <option key={s} value={s}>{SOURCE_LABELS[s]}</option>
                    ))}
                  </select>
                </label>
                <label className="space-y-1 text-sm">
                  <span className="text-muted-foreground">
                    {source === 'brightdata' ? 'Company name on LinkedIn' : 'Board name'}
                  </span>
                  <div className="flex gap-2">
                    <Input
                      value={board}
                      onChange={(e) => setBoard(e.target.value)}
                      placeholder={source === 'brightdata' ? 'Revolut' : 'e.g. wealthsimple'}
                    />
                    {source !== 'brightdata' && (
                      <Button type="button" variant="outline" onClick={handleCheckBoard}
                        disabled={!board.trim() || detect.isPending}>
                        Check
                      </Button>
                    )}
                  </div>
                </label>
              </div>
            ) : (
              <p className="text-sm text-muted-foreground">
                Board: <span className="font-medium text-foreground">{SOURCE_LABELS[source]} / {board}</span>{' '}
                <button type="button" className="underline underline-offset-2" onClick={() => setManual(true)}>
                  change
                </button>
              </p>
            )}
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="space-y-1 text-sm">
                <span className="text-muted-foreground">Display name</span>
                <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="Wealthsimple" />
              </label>
              <label className="space-y-1 text-sm">
                <span className="text-muted-foreground">Name on LinkedIn (if different)</span>
                <Input
                  value={linkedinName}
                  onChange={(e) => setLinkedinName(e.target.value)}
                  placeholder="Keeps a role found on both from being stored twice"
                />
              </label>
            </div>
            {source === 'brightdata' && (
              <p className="text-xs text-muted-foreground">
                Searched on LinkedIn for Product Manager roles in Canada once a day (one paid search). Closed roles
                aren't tracked for these.
              </p>
            )}
            {source !== 'brightdata' && !previewed && (
              <p className="text-xs text-muted-foreground">Check the board to preview its jobs before adding it.</p>
            )}
            <div className="flex gap-2 justify-end">
              <Button variant="ghost" onClick={reset}>Cancel</Button>
              <Button onClick={handleAdd} disabled={!ready || create.isPending}>
                {create.isPending && <Loader2 className="w-4 h-4 mr-2 animate-spin" />}
                Add company
              </Button>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function DetectPreview({ result }: { result: TargetDetectResult }) {
  if (!result.source) {
    return (
      <p className="text-sm text-amber-700 dark:text-amber-400 flex items-start gap-2">
        <AlertCircle className="w-4 h-4 mt-0.5 shrink-0" />
        <span>
          {result.note || 'No board found.'} Enter the board below, or choose "LinkedIn search" to search LinkedIn for
          the company once a day.
        </span>
      </p>
    );
  }
  if (result.error) {
    return (
      <p className="text-sm text-destructive flex items-start gap-2">
        <AlertCircle className="w-4 h-4 mt-0.5 shrink-0" />
        <span>{result.error}</span>
      </p>
    );
  }
  return (
    <div className="space-y-2 text-sm">
      <p className="flex items-center gap-2">
        <CheckCircle2 className="w-4 h-4 text-emerald-600 shrink-0" />
        <span>
          Found the {SOURCE_LABELS[result.source]} board <span className="font-medium">{result.board}</span>:{' '}
          {result.total_jobs} jobs, {result.product_roles} Product, {result.wanted_roles} in Canada or remote.
        </span>
      </p>
      {result.sample.length > 0 ? (
        <ul className="space-y-1 pl-6">
          {result.sample.map((role, i) => (
            <li key={i} className={cn('flex flex-wrap gap-x-2', !role.wanted && 'text-muted-foreground')}>
              <span>{role.title}</span>
              <span className="text-muted-foreground">· {role.location || 'no location'}</span>
            </li>
          ))}
        </ul>
      ) : (
        result.sample_titles.length > 0 && (
          <p className="pl-6 text-muted-foreground">
            No Product roles right now. Other jobs: {result.sample_titles.join(', ')}
          </p>
        )
      )}
      <p className="pl-6 text-xs text-muted-foreground">
        Check these are this company's jobs: a board name can belong to a different company.
      </p>
    </div>
  );
}

// ---------------------------------------------------------------------------
// The list
// ---------------------------------------------------------------------------

const POSTING_STATUS: Record<string, { label: string; variant: 'success' | 'warning' | 'secondary' | 'outline' }> = {
  alerted: { label: 'Alerted', variant: 'success' },
  matched: { label: 'Alert pending', variant: 'success' },
  below_bar: { label: 'Below alert bar', variant: 'secondary' },
  error: { label: "Couldn't score", variant: 'warning' },
  known: { label: 'Already matched', variant: 'secondary' },
  new: { label: 'Waiting to match', variant: 'warning' },
  baseline: { label: 'Open before watching', variant: 'outline' },
};

function PostingRow({ posting }: { posting: TargetPosting }) {
  const status = POSTING_STATUS[posting.status] ?? { label: posting.status, variant: 'outline' as const };
  return (
    <li className={cn('flex flex-col gap-1 py-2 sm:flex-row sm:items-center sm:justify-between', posting.closed_at && 'opacity-60')}>
      <div className="min-w-0">
        {posting.url ? (
          <a href={posting.url} target="_blank" rel="noreferrer" className="font-medium hover:underline inline-flex items-center gap-1">
            {posting.title}
            <ExternalLink className="w-3 h-3 shrink-0" />
          </a>
        ) : (
          <span className="font-medium">{posting.title}</span>
        )}
        <p className="text-xs text-muted-foreground">
          {posting.location || 'No location'} · first seen {formatDateTime(posting.first_seen_at)}
        </p>
      </div>
      <div className="flex items-center gap-2 shrink-0">
        {posting.match_score !== null && <span className="text-sm tabular-nums">{posting.match_score}%</span>}
        {posting.closed_at ? (
          <Badge variant="outline">Closed {formatDateTime(posting.closed_at)}</Badge>
        ) : (
          <Badge variant={status.variant}>{status.label}</Badge>
        )}
      </div>
    </li>
  );
}

function TargetRow({ target }: { target: TargetCompany }) {
  const toast = useToastActions();
  const update = useUpdateTarget();
  const remove = useDeleteTarget();
  const [open, setOpen] = useState(false);
  const postings = useTargetPostings(open ? target.id : null);

  const toggle = async () => {
    try {
      await update.mutateAsync({ id: target.id, params: { enabled: !target.enabled } });
    } catch (error) {
      toast.error("Couldn't update it", error instanceof Error ? error.message : 'Unknown error');
    }
  };

  const handleDelete = async () => {
    if (!confirm(`Stop watching ${target.name}? Jobs and matches it found stay in Matches.`)) return;
    try {
      await remove.mutateAsync(target.id);
      toast.success('Removed', target.name);
    } catch (error) {
      toast.error("Couldn't remove it", error instanceof Error ? error.message : 'Unknown error');
    }
  };

  const failing = target.last_status === 'error';

  return (
    <Card className={cn('border-border/50', !target.enabled && 'opacity-70')}>
      <CardContent className="p-4 space-y-3">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="font-semibold">{target.name}</h3>
              <Badge variant="secondary">{SOURCE_LABELS[target.source]}</Badge>
              {!target.enabled && <Badge variant="outline">Paused</Badge>}
              {failing && <Badge variant="warning">Read failed{target.consecutive_failures > 1 ? ` ×${target.consecutive_failures}` : ''}</Badge>}
            </div>
            <p className="text-sm text-muted-foreground">
              {target.open_product_roles} open Product role{target.open_product_roles === 1 ? '' : 's'}
              {target.total_jobs !== null && ` · ${target.total_jobs} jobs on the board`}
              {' · '}
              {target.last_checked_at ? `checked ${formatDateTime(target.last_checked_at)}` : 'not checked yet'}
            </p>
            {failing && target.last_error && <p className="text-xs text-destructive break-words">{target.last_error}</p>}
          </div>
          <div className="flex items-center gap-1 shrink-0">
            {target.careers_url && (
              <Button asChild variant="ghost" size="icon" aria-label={`Open ${target.name}'s careers page`}>
                <a href={target.careers_url} target="_blank" rel="noreferrer">
                  <ExternalLink className="w-4 h-4" />
                </a>
              </Button>
            )}
            <Button variant="ghost" size="icon" onClick={toggle} disabled={update.isPending}
              aria-label={`${target.enabled ? 'Pause' : 'Resume'} ${target.name}`}>
              {target.enabled ? <Pause className="w-4 h-4" /> : <Play className="w-4 h-4" />}
            </Button>
            <Button variant="ghost" size="icon" onClick={handleDelete} disabled={remove.isPending} aria-label={`Remove ${target.name}`}>
              <Trash2 className="w-4 h-4" />
            </Button>
            <Button variant="ghost" size="icon" onClick={() => setOpen((o) => !o)} aria-label={`Show ${target.name}'s Product roles`}
              aria-expanded={open}>
              {open ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />}
            </Button>
          </div>
        </div>

        {open && (
          <div className="border-t border-border/50 pt-2">
            {postings.isLoading && (
              <Loader2 className="w-4 h-4 animate-spin text-muted-foreground" aria-label="Loading roles" />
            )}
            {postings.isError && (
              <p className="text-sm text-destructive py-2">Couldn't load this company's roles.</p>
            )}
            {postings.data && postings.data.length === 0 && (
              <p className="text-sm text-muted-foreground py-2">No Product roles seen on this board yet.</p>
            )}
            {postings.data && postings.data.length > 0 && (
              <ul className="divide-y divide-border/50">
                {postings.data.map((p) => <PostingRow key={p.id} posting={p} />)}
              </ul>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export function TargetCompanies() {
  const toast = useToastActions();
  const { data: targets, isLoading, error } = useTargets();
  const { data: settings } = useTargetSettings();
  const checkNow = useCheckTargetsNow();
  const bar = settings?.alert_min_score ?? 50;

  const handleCheck = async () => {
    try {
      await checkNow.mutateAsync(false);
      toast.success('Checking boards', 'Results show up here in a minute or two. LinkedIn searches only run with the first scheduled check of the day.');
    } catch (e) {
      toast.error("Couldn't start the check", e instanceof Error ? e.message : 'Unknown error');
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div className="space-y-1">
          <motion.h1 className="text-3xl font-bold tracking-tight" initial={{ opacity: 0, y: -10 }} animate={{ opacity: 1, y: 0 }}>
            Target Companies
          </motion.h1>
          <p className="text-muted-foreground">
            New Product roles at these companies, in Canada or remote, get their own Telegram alert when they score {bar}
            {' '}or more.
            {settings?.enabled && settings.check_times.length > 0 && (
              <> Boards are checked at {settings.check_times.join(', ')} (Toronto time).</>
            )}
          </p>
          {settings && !settings.enabled && (
            <p className="text-sm text-amber-700 dark:text-amber-400">
              Scheduled checks are off (TARGET_COMPANIES_ENABLED). Use Check now to read the boards.
            </p>
          )}
        </div>
        <Button variant="outline" onClick={handleCheck} disabled={checkNow.isPending || !targets?.length} className="shrink-0">
          {checkNow.isPending ? <Loader2 className="w-4 h-4 mr-2 animate-spin" /> : <RefreshCw className="w-4 h-4 mr-2" />}
          Check now
        </Button>
      </div>

      <AddTarget />

      {error && (
        <p className="flex items-center gap-2 text-destructive">
          <AlertCircle className="w-4 h-4" /> Couldn't load target companies.
        </p>
      )}
      {isLoading && <Loader2 className="w-5 h-5 animate-spin text-muted-foreground" aria-label="Loading" />}
      {targets && targets.length === 0 && (
        <div className="flex flex-col items-center gap-2 py-12 text-muted-foreground">
          <Building2 className="w-8 h-8" />
          <p>No target companies yet. Add one above.</p>
        </div>
      )}
      {targets && targets.length > 0 && (
        <div className="space-y-3">
          {targets.map((t) => <TargetRow key={t.id} target={t} />)}
        </div>
      )}
    </div>
  );
}
