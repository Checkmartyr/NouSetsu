import React, { useEffect, useMemo, useState } from 'react';
import {
  BookMarked,
  BookOpen,
  CheckCircle2,
  FolderOpen,
  LayoutGrid,
  Library as LibraryIcon,
  List,
  Loader2,
  Play,
  Plus,
  RefreshCw,
  Search,
  Sparkles,
  X,
} from 'lucide-react';
import { ProjectMeta } from '../types/trace';
import { TranslationStatus, WorkspaceTab } from '../types/dashboard';
import { API_BASE } from '../services/apiBase';
import { fetchTranslationStatus } from '../services/dashboardApi';
import { useSessionState } from '../services/navigation';

interface LibraryViewProps {
  projects: ProjectMeta[];
  activeProject: ProjectMeta | null;
  projectsDirName: string;
  isRefreshing?: boolean;
  onOpenProject: (projectPath: string, targetWorkspace: WorkspaceTab) => void;
  onOpenNewProjectModal: () => void;
  onOpenExternalFolder: () => void;
  onRefresh: () => void;
}

type StatusFilter = 'all' | 'in-progress' | 'completed' | 'not-started';
type SortOption = 'recent' | 'title' | 'progress' | 'chapters';
type ViewMode = 'shelf' | 'list';

interface CoverPalette {
  cloth: string;
  spine: string;
  border: string;
  accent: string;
  foil: string;
}

const CLOTH_PALETTES: CoverPalette[] = [
  { cloth: '#46262a', spine: '#331a1d', border: '#64393f', accent: '#e4b8b2', foil: '#c9938b' },
  { cloth: '#253932', spine: '#192823', border: '#38554b', accent: '#a8cfc0', foil: '#7fa898' },
  { cloth: '#453426', spine: '#32251b', border: '#614a37', accent: '#dec5a4', foil: '#b99c77' },
  { cloth: '#273142', spine: '#1b2330', border: '#3b4a63', accent: '#b2c5e3', foil: '#859bbd' },
  { cloth: '#3b2b3d', spine: '#2a1e2c', border: '#553f58', accent: '#cfb7d4', foil: '#a78aad' },
  { cloth: '#383625', spine: '#282619', border: '#524f37', accent: '#d2cda2', foil: '#aca67a' },
];

const sameProject = (a?: string | null, b?: string | null) =>
  (a || '').replace(/\\/g, '/').toLowerCase() === (b || '').replace(/\\/g, '/').toLowerCase();

function hashString(text: string): number {
  let hash = 0;
  for (let i = 0; i < text.length; i++) {
    hash = ((hash << 5) - hash + text.charCodeAt(i)) | 0;
  }
  return Math.abs(hash);
}

function getCoverPalette(project: ProjectMeta): CoverPalette {
  const key = `${project.genre || 'general'}:${project.title || project.name}`;
  return CLOTH_PALETTES[hashString(key) % CLOTH_PALETTES.length];
}

function getProjectProgress(project: ProjectMeta) {
  const raw = Math.max(0, project.raw_chapters_count ?? 0);
  const translated = Math.max(0, project.translated_chapters_count ?? 0);
  const pct = raw > 0 ? Math.min(100, Math.round((translated / raw) * 100)) : translated > 0 ? 100 : 0;
  const status: Exclude<StatusFilter, 'all'> =
    raw > 0 && translated >= raw
      ? 'completed'
      : translated > 0
      ? 'in-progress'
      : 'not-started';
  return { raw, translated, pct, status };
}

const FALLBACK_COVER_CANDIDATES = ['cover.webp', 'cover.jpg', 'cover.jpeg', 'cover.png'];

function buildAssetUrl(projectPath: string, assetRelPath: string): string {
  const params = new URLSearchParams({ project_path: projectPath });
  const encoded = assetRelPath
    .split('/')
    .map((seg) => encodeURIComponent(seg))
    .join('/');
  return `${API_BASE}/api/project/assets/${encoded}?${params.toString()}`;
}

function getCoverCandidates(project: ProjectMeta): string[] {
  if (typeof project.cover_image === 'string' && project.cover_image.trim()) {
    return [project.cover_image.trim()];
  }
  if (project.cover_image === null) {
    return [];
  }
  // When cover_image is undefined (older / un-restarted backend), probe canonical assets/cover.* filenames
  return FALLBACK_COVER_CANDIDATES;
}

function formatLanguageRoute(project: ProjectMeta): string {
  const src = project.source_language && project.source_language !== 'auto' ? project.source_language : 'Auto';
  const tgt = project.target_language || 'English';
  return `${src} → ${tgt}`;
}

export const LibraryView: React.FC<LibraryViewProps> = ({
  projects,
  activeProject,
  projectsDirName,
  isRefreshing = false,
  onOpenProject,
  onOpenNewProjectModal,
  onOpenExternalFolder,
  onRefresh,
}) => {
  const [searchQuery, setSearchQuery] = useSessionState<string>(null, 'library', 'searchQuery', '');
  const [statusFilter, setStatusFilter] = useSessionState<StatusFilter>(null, 'library', 'statusFilter', 'all');
  const [genreFilter, setGenreFilter] = useSessionState<string>(null, 'library', 'genreFilter', 'all');
  const [sortBy, setSortBy] = useSessionState<SortOption>(null, 'library', 'sortBy', 'recent');
  const [viewMode, setViewMode] = useSessionState<ViewMode>(null, 'library', 'viewMode', 'shelf');
  const [translationStatus, setTranslationStatus] = useState<TranslationStatus | null>(null);
  const [coverAttemptIndex, setCoverAttemptIndex] = useState<Record<string, number>>({});

  const coverSignature = useMemo(
    () => projects.map((p) => `${p.path}:${p.cover_image ?? ''}`).join('|'),
    [projects]
  );
  useEffect(() => {
    setCoverAttemptIndex({});
  }, [coverSignature]);

  useEffect(() => {
    let mounted = true;
    const loadStatus = async () => {
      const s = await fetchTranslationStatus();
      if (mounted) setTranslationStatus(s);
    };
    void loadStatus();
    const interval = setInterval(() => {
      void loadStatus();
    }, 3000);
    return () => {
      mounted = false;
      clearInterval(interval);
    };
  }, []);

  const genres = useMemo(() => {
    const set = new Set<string>();
    for (const p of projects) {
      if (p.genre && p.genre.trim()) set.add(p.genre.trim().toLowerCase());
    }
    return Array.from(set).sort();
  }, [projects]);

  const effectiveGenreFilter = genreFilter !== 'all' && !genres.includes(genreFilter) ? 'all' : genreFilter;

  const summary = useMemo(() => {
    let completed = 0;
    let inProgress = 0;
    let totalRaw = 0;
    let totalTranslated = 0;
    for (const p of projects) {
      const prog = getProjectProgress(p);
      totalRaw += prog.raw;
      totalTranslated += prog.translated;
      if (prog.status === 'completed') completed++;
      else if (prog.status === 'in-progress') inProgress++;
    }
    return { total: projects.length, completed, inProgress, totalRaw, totalTranslated };
  }, [projects]);

  const filteredProjects = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    const list = projects.filter((p) => {
      const prog = getProjectProgress(p);
      if (statusFilter !== 'all' && prog.status !== statusFilter) return false;
      if (effectiveGenreFilter !== 'all' && (p.genre || 'general').trim().toLowerCase() !== effectiveGenreFilter) {
        return false;
      }
      if (q) {
        const haystack = `${p.title || ''} ${p.name || ''} ${p.genre || ''} ${p.source_language || ''} ${p.target_language || ''}`.toLowerCase();
        if (!haystack.includes(q)) return false;
      }
      return true;
    });

    const activePath = activeProject?.path;
    return [...list].sort((a, b) => {
      if (sortBy === 'title') {
        return (a.title || a.name).localeCompare(b.title || b.name, undefined, { sensitivity: 'base' });
      }
      if (sortBy === 'progress') {
        const pa = getProjectProgress(a);
        const pb = getProjectProgress(b);
        if (pb.pct !== pa.pct) return pb.pct - pa.pct;
        return pb.translated - pa.translated;
      }
      if (sortBy === 'chapters') {
        const ra = a.raw_chapters_count ?? 0;
        const rb = b.raw_chapters_count ?? 0;
        if (rb !== ra) return rb - ra;
        return (a.title || a.name).localeCompare(b.title || b.name);
      }
      // Default: 'recent'
      const ma = a.last_updated_mtime ?? a.latest_trace_mtime ?? 0;
      const mb = b.last_updated_mtime ?? b.latest_trace_mtime ?? 0;
      if (mb !== ma) return mb - ma;
      const aActive = sameProject(a.path, activePath) ? 1 : 0;
      const bActive = sameProject(b.path, activePath) ? 1 : 0;
      if (bActive !== aActive) return bActive - aActive;
      return (a.title || a.name).localeCompare(b.title || b.name, undefined, { sensitivity: 'base' });
    });
  }, [projects, searchQuery, statusFilter, effectiveGenreFilter, sortBy, activeProject?.path]);

  const hasFilters = Boolean(searchQuery.trim() || statusFilter !== 'all' || effectiveGenreFilter !== 'all');

  const clearFilters = () => {
    setSearchQuery('');
    setStatusFilter('all');
    setGenreFilter('all');
  };

  const renderCover = (project: ProjectMeta, compact = false) => {
    const displayTitle = project.title || project.name;
    const candidates = getCoverCandidates(project);
    const attemptIdx = coverAttemptIndex[project.path] ?? 0;
    const activeCandidate = candidates[attemptIdx] ?? null;
    const coverUrl = activeCandidate ? buildAssetUrl(project.path, activeCandidate) : null;
    const handleCoverError = () => {
      setCoverAttemptIndex((prev) => ({
        ...prev,
        [project.path]: (prev[project.path] ?? 0) + 1,
      }));
    };
    const palette = getCoverPalette(project);
    const prog = getProjectProgress(project);
    const isActive = sameProject(project.path, activeProject?.path);
    const isTranslating = Boolean(
      translationStatus?.is_running && sameProject(translationStatus.active_project_path, project.path)
    );

    if (compact) {
      return (
        <div
          className="relative w-11 h-16 shrink-0 rounded-[3px] overflow-hidden border shadow-sm select-none"
          style={{
            backgroundColor: palette.cloth,
            borderColor: isActive ? '#dad2c1' : palette.border,
          }}
        >
          {coverUrl ? (
            <img
              key={coverUrl}
              src={coverUrl}
              alt={`${displayTitle} cover`}
              loading="lazy"
              onError={handleCoverError}
              className="w-full h-full object-cover"
            />
          ) : (
            <div className="w-full h-full flex items-center justify-center p-1 relative">
              <div
                className="absolute inset-y-0 left-0 w-1.5 opacity-80"
                style={{ backgroundColor: palette.spine }}
              />
              <span
                className="font-serif-prose text-[9px] leading-tight text-center line-clamp-3 pl-1"
                style={{ color: palette.accent }}
              >
                {displayTitle}
              </span>
            </div>
          )}
          <div className="pointer-events-none absolute inset-y-0 left-0 w-1.5 bg-gradient-to-r from-black/35 to-transparent" />
        </div>
      );
    }

    return (
      <div className="relative">
        <div
          className={`relative aspect-[2/3] w-full rounded-t-[4px] rounded-b-[2px] overflow-hidden border transition-all duration-200 group-hover:-translate-y-1 group-hover:shadow-[0_14px_24px_-8px_rgba(0,0,0,0.65)] select-none ${
            isActive
              ? 'border-[#dad2c1] ring-1 ring-[#dad2c1]/60 shadow-[0_10px_20px_-6px_rgba(0,0,0,0.6)]'
              : 'border-[#4a423b] group-hover:border-[#7a6f64] shadow-[0_8px_16px_-6px_rgba(0,0,0,0.55)]'
          }`}
          style={{ backgroundColor: palette.cloth }}
        >
          {coverUrl ? (
            <img
              key={coverUrl}
              src={coverUrl}
              alt={`${displayTitle} cover`}
              loading="lazy"
              onError={handleCoverError}
              className="w-full h-full object-cover transition-transform duration-300 group-hover:scale-[1.03]"
            />
          ) : (
            <div className="w-full h-full flex flex-col justify-between p-3.5 pl-5 relative">
              {/* Left cloth binding spine */}
              <div
                className="absolute inset-y-0 left-0 w-3 border-r border-black/25"
                style={{ backgroundColor: palette.spine }}
              />
              <div className="absolute inset-y-0 left-3 w-px bg-white/10" />

              {/* Top foil hairline & genre stamp */}
              <div className="space-y-1.5 pt-1">
                <div className="h-px w-full opacity-40" style={{ backgroundColor: palette.foil }} />
                <div
                  className="text-[9px] font-mono uppercase tracking-[0.14em] truncate opacity-85"
                  style={{ color: palette.accent }}
                >
                  {project.genre || 'novel'}
                </div>
              </div>

              {/* Center literary serif title */}
              <div className="my-auto py-2">
                <h3
                  className="font-serif-prose text-[17px] leading-[1.22] tracking-tight text-[#f7f5f0] line-clamp-4 break-words drop-shadow-xs"
                  title={displayTitle}
                >
                  {displayTitle}
                </h3>
              </div>

              {/* Bottom foil stamp & language pair */}
              <div className="space-y-1.5 pb-0.5">
                <div
                  className="text-[10px] font-mono truncate opacity-80"
                  style={{ color: palette.accent }}
                >
                  {formatLanguageRoute(project)}
                </div>
                <div className="h-px w-full opacity-40" style={{ backgroundColor: palette.foil }} />
              </div>
            </div>
          )}

          {/* Subtle book-spine & page-edge overlay for both photo & cloth covers */}
          <div className="pointer-events-none absolute inset-y-0 left-0 w-3 bg-gradient-to-r from-black/35 via-white/8 to-transparent" />
          <div className="pointer-events-none absolute inset-y-0 right-0 w-1 bg-gradient-to-l from-white/15 to-transparent" />

          {/* Top-left Status Badges */}
          <div className="absolute top-2 left-2.5 right-2 flex flex-wrap items-start justify-between gap-1 pointer-events-none">
            <div className="flex flex-col gap-1 items-start">
              {isTranslating && (
                <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[2px] bg-amber-950/90 text-amber-200 border border-amber-500/50 text-[10px] font-mono font-medium shadow-sm backdrop-blur-xs">
                  <Loader2 className="w-2.5 h-2.5 animate-spin shrink-0" />
                  <span>
                    Translating{translationStatus?.active_chapter ? ` Ch.${translationStatus.active_chapter}` : ''}
                  </span>
                </span>
              )}
              {isActive && (
                <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[2px] bg-[#f7f5f0]/95 text-[#2b2622] text-[10px] font-mono font-semibold tracking-wide shadow-sm">
                  <Sparkles className="w-2.5 h-2.5 shrink-0" />
                  <span>ACTIVE</span>
                </span>
              )}
            </div>

            {prog.raw > 0 && (
              <span
                className={`inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-[2px] text-[10px] font-mono font-medium shadow-sm backdrop-blur-xs border ${
                  prog.status === 'completed'
                    ? 'bg-emerald-950/90 text-emerald-200 border-emerald-600/50'
                    : 'bg-[#2b2622]/85 text-[#f7f5f0] border-[#544d47]'
                }`}
              >
                {prog.status === 'completed' && <CheckCircle2 className="w-2.5 h-2.5 shrink-0" />}
                <span>{prog.pct}%</span>
              </span>
            )}
          </div>

          {/* Bottom progress strip integrated into cover edge */}
          {prog.raw > 0 && (
            <div className="absolute inset-x-0 bottom-0 h-1 bg-black/45">
              <div
                className={`h-full transition-all duration-300 ${
                  prog.status === 'completed' ? 'bg-emerald-400' : 'bg-[#dad2c1]'
                }`}
                style={{ width: `${prog.pct}%` }}
              />
            </div>
          )}
        </div>

        {/* Tactile Wooden / Espresso Bookshelf Ledge */}
        <div
          aria-hidden="true"
          className="h-2 -mx-1.5 rounded-b-[3px] bg-gradient-to-b from-[#4c4239] via-[#3a332d] to-[#231e1b] border-t border-[#5e5248]/60 shadow-[0_6px_10px_-3px_rgba(0,0,0,0.65)]"
        />
      </div>
    );
  };

  return (
    <main className="h-full overflow-y-auto bg-[#2b2622] text-[#f7f5f0]">
      <div className="max-w-[1440px] mx-auto px-4 sm:px-6 lg:px-8 py-6 space-y-5">
        {/* Header Bar */}
        <div className="flex flex-col sm:flex-row sm:items-end justify-between gap-4 border-b border-[#3f3a36] pb-4">
          <div className="space-y-1 min-w-0">
            <div className="flex items-center gap-2.5 flex-wrap">
              <LibraryIcon className="w-5 h-5 text-[#dad2c1] shrink-0" />
              <h1 className="font-serif-prose text-2xl sm:text-3xl tracking-tight text-[#f7f5f0] leading-none">
                Novel Library
              </h1>
              <span className="text-[11px] font-mono px-2 py-0.5 rounded-[3px] bg-[#383330] text-[#c9c0ad] border border-[#3f3a36]">
                {projectsDirName}/
              </span>
            </div>
            <p className="text-xs text-[#aea69c] flex flex-wrap items-center gap-x-3 gap-y-1">
              <span>
                <strong className="text-[#dad2c1] font-medium">{summary.total}</strong>{' '}
                {summary.total === 1 ? 'novel' : 'novels'}
              </span>
              <span aria-hidden="true">·</span>
              <span>
                <strong className="text-emerald-300 font-medium">{summary.completed}</strong> completed
              </span>
              <span aria-hidden="true">·</span>
              <span>
                <strong className="text-[#dad2c1] font-medium">{summary.inProgress}</strong> in progress
              </span>
              {summary.totalRaw > 0 && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="font-mono text-[11px]">
                    {summary.totalTranslated.toLocaleString()} / {summary.totalRaw.toLocaleString()} ch translated
                  </span>
                </>
              )}
            </p>
          </div>

          <div className="flex items-center gap-2 flex-wrap shrink-0">
            <button
              type="button"
              onClick={onRefresh}
              className="btn-secondary"
              title="Refresh library"
              aria-label="Refresh library"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isRefreshing ? 'animate-spin' : ''}`} />
              <span className="hidden sm:inline">Refresh</span>
            </button>
            <button
              type="button"
              onClick={onOpenExternalFolder}
              className="btn-secondary"
              title="Open an existing novel project folder from disk"
            >
              <FolderOpen className="w-3.5 h-3.5" />
              <span>Open Folder</span>
            </button>
            <button
              type="button"
              onClick={onOpenNewProjectModal}
              className="btn-primary"
            >
              <Plus className="w-3.5 h-3.5" />
              <span>New Novel</span>
            </button>
          </div>
        </div>

        {/* Filter, Search, Sort & View Mode Toolbar */}
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3 bg-[#332d29] border border-[#3f3a36] rounded-[4px] p-3">
          {/* Search Input */}
          <div className="relative flex-1 min-w-0 max-w-md">
            <Search className="w-3.5 h-3.5 text-[#aea69c] absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Search novels by title, genre, or language..."
              aria-label="Search novels"
              className="input-text w-full pl-8 pr-7"
            />
            {searchQuery && (
              <button
                type="button"
                onClick={() => setSearchQuery('')}
                aria-label="Clear search"
                className="absolute right-2 top-1/2 -translate-y-1/2 text-[#aea69c] hover:text-[#f7f5f0] cursor-pointer"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>

          {/* Filter Pills & Controls */}
          <div className="flex flex-wrap items-center gap-2">
            {/* Status Filter Pills */}
            <div
              role="group"
              aria-label="Filter by translation status"
              className="flex items-center gap-0.5 bg-[#2b2622] border border-[#3f3a36] rounded-[3px] p-0.5"
            >
              {(
                [
                  { id: 'all', label: 'All' },
                  { id: 'in-progress', label: 'In Progress' },
                  { id: 'completed', label: 'Completed' },
                  { id: 'not-started', label: 'Not Started' },
                ] as { id: StatusFilter; label: string }[]
              ).map((pill) => {
                const active = statusFilter === pill.id;
                return (
                  <button
                    key={pill.id}
                    type="button"
                    aria-pressed={active}
                    onClick={() => setStatusFilter(pill.id)}
                    className={`px-2 py-1 text-[11px] rounded-[2px] transition-colors cursor-pointer whitespace-nowrap ${
                      active
                        ? 'bg-[#383330] text-[#f7f5f0] border border-[#544d47] font-medium'
                        : 'text-[#c9c0ad] hover:text-[#f7f5f0]'
                    }`}
                  >
                    {pill.label}
                  </button>
                );
              })}
            </div>

            {/* Genre Filter */}
            {genres.length > 1 && (
              <select
                value={effectiveGenreFilter}
                onChange={(e) => setGenreFilter(e.target.value)}
                aria-label="Filter by genre"
                className="input-text text-xs cursor-pointer capitalize"
              >
                <option value="all">All genres</option>
                {genres.map((g) => (
                  <option key={g} value={g}>
                    {g}
                  </option>
                ))}
              </select>
            )}

            {/* Sort Selector */}
            <select
              value={sortBy}
              onChange={(e) => setSortBy(e.target.value as SortOption)}
              aria-label="Sort novels"
              className="input-text text-xs cursor-pointer"
            >
              <option value="recent">Sort: Recently Updated</option>
              <option value="title">Sort: Title (A–Z)</option>
              <option value="progress">Sort: Progress (%)</option>
              <option value="chapters">Sort: Most Chapters</option>
            </select>

            {/* View Mode Toggle */}
            <div
              role="group"
              aria-label="Library view mode"
              className="flex items-center gap-0.5 bg-[#2b2622] border border-[#3f3a36] rounded-[3px] p-0.5"
            >
              <button
                type="button"
                aria-label="Bookshelf view"
                aria-pressed={viewMode === 'shelf'}
                onClick={() => setViewMode('shelf')}
                title="Bookshelf view"
                className={`p-1.5 rounded-[2px] transition-colors cursor-pointer ${
                  viewMode === 'shelf'
                    ? 'bg-[#383330] text-[#f7f5f0] border border-[#544d47]'
                    : 'text-[#aea69c] hover:text-[#f7f5f0]'
                }`}
              >
                <LayoutGrid className="w-3.5 h-3.5" />
              </button>
              <button
                type="button"
                aria-label="List view"
                aria-pressed={viewMode === 'list'}
                onClick={() => setViewMode('list')}
                title="Compact list view"
                className={`p-1.5 rounded-[2px] transition-colors cursor-pointer ${
                  viewMode === 'list'
                    ? 'bg-[#383330] text-[#f7f5f0] border border-[#544d47]'
                    : 'text-[#aea69c] hover:text-[#f7f5f0]'
                }`}
              >
                <List className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        </div>

        {/* Empty States or Shelf/List Content */}
        {projects.length === 0 ? (
          <div className="bg-[#332d29] border border-[#3f3a36] rounded-[6px] p-12 text-center space-y-4">
            <LibraryIcon className="w-10 h-10 text-[#aea69c] mx-auto" />
            <div className="space-y-1">
              <h2 className="font-serif-prose text-xl text-[#f7f5f0]">Your bookshelf is empty</h2>
              <p className="text-xs text-[#aea69c] max-w-md mx-auto">
                Create a new novel project or open an existing project folder to start building your library.
              </p>
            </div>
            <div className="flex items-center justify-center gap-2 pt-1">
              <button type="button" onClick={onOpenNewProjectModal} className="btn-primary">
                <Plus className="w-3.5 h-3.5" />
                <span>Create First Novel</span>
              </button>
              <button type="button" onClick={onOpenExternalFolder} className="btn-secondary">
                <FolderOpen className="w-3.5 h-3.5" />
                <span>Open Folder</span>
              </button>
            </div>
          </div>
        ) : filteredProjects.length === 0 ? (
          <div className="bg-[#332d29] border border-[#3f3a36] rounded-[6px] p-10 text-center space-y-3">
            <p className="text-sm text-[#dad2c1]">No novels match your current search or filter.</p>
            {hasFilters && (
              <button type="button" onClick={clearFilters} className="btn-secondary">
                Clear filters
              </button>
            )}
          </div>
        ) : viewMode === 'shelf' ? (
          <div
            data-testid="library-bookshelf"
            className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6 gap-x-5 gap-y-8 pt-2 pb-8"
          >
            {filteredProjects.map((project) => {
              const displayTitle = project.title || project.name;
              const prog = getProjectProgress(project);
              const isActive = sameProject(project.path, activeProject?.path);

              return (
                <article
                  key={project.path}
                  data-testid="library-book-card"
                  data-project-path={project.path}
                  data-active={isActive ? 'true' : 'false'}
                  className="group flex flex-col min-w-0"
                >
                  {/* Clickable Book Cover */}
                  <button
                    type="button"
                    onClick={() => onOpenProject(project.path, 'studio')}
                    aria-label={`Open ${displayTitle} in Studio`}
                    className="text-left focus:outline-none focus-visible:ring-2 focus-visible:ring-[#dad2c1] rounded-[4px] cursor-pointer"
                  >
                    {renderCover(project, false)}
                  </button>

                  {/* Book Metadata Plaque */}
                  <div className="pt-2.5 flex-1 flex flex-col justify-between gap-2 min-w-0">
                    <div className="space-y-1 min-w-0">
                      <button
                        type="button"
                        onClick={() => onOpenProject(project.path, 'studio')}
                        title={displayTitle}
                        className="text-left text-xs font-medium text-[#f7f5f0] hover:text-[#dad2c1] line-clamp-2 leading-snug break-words cursor-pointer w-full"
                      >
                        {displayTitle}
                      </button>
                      <div className="flex items-center justify-between gap-1 text-[10px] text-[#aea69c] font-mono">
                        <span className="truncate">{formatLanguageRoute(project)}</span>
                        <span className="shrink-0 text-[#c9c0ad]">
                          {prog.raw > 0 ? `${prog.translated}/${prog.raw}` : '0 ch'}
                        </span>
                      </div>
                    </div>

                    {/* Quick Workspace Jump Buttons */}
                    <div className="grid grid-cols-3 gap-1 pt-0.5">
                      <button
                        type="button"
                        onClick={() => onOpenProject(project.path, 'studio')}
                        aria-label={`Studio for ${displayTitle}`}
                        title={`Open ${displayTitle} in Studio`}
                        className="flex items-center justify-center gap-1 py-1 px-1.5 rounded-[3px] text-[10px] font-medium bg-[#383330] hover:bg-[#4a433d] text-[#f7f5f0] border border-[#3f3a36] hover:border-[#544d47] transition-colors cursor-pointer"
                      >
                        <Play className="w-2.5 h-2.5 fill-current shrink-0" />
                        <span>Studio</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => onOpenProject(project.path, 'reader')}
                        aria-label={`Read ${displayTitle}`}
                        title={`Open ${displayTitle} in Reader`}
                        className="flex items-center justify-center gap-1 py-1 px-1.5 rounded-[3px] text-[10px] font-medium bg-[#332d29] hover:bg-[#453f3a] text-[#c9c0ad] hover:text-[#f7f5f0] border border-[#3f3a36] hover:border-[#544d47] transition-colors cursor-pointer"
                      >
                        <BookOpen className="w-2.5 h-2.5 shrink-0" />
                        <span>Read</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => onOpenProject(project.path, 'bible')}
                        aria-label={`Bible for ${displayTitle}`}
                        title={`Open ${displayTitle} Novel Bible`}
                        className="flex items-center justify-center gap-1 py-1 px-1.5 rounded-[3px] text-[10px] font-medium bg-[#332d29] hover:bg-[#453f3a] text-[#c9c0ad] hover:text-[#f7f5f0] border border-[#3f3a36] hover:border-[#544d47] transition-colors cursor-pointer"
                      >
                        <BookMarked className="w-2.5 h-2.5 shrink-0" />
                        <span>Bible</span>
                      </button>
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        ) : (
          <div
            data-testid="library-list"
            className="divide-y divide-[#3f3a36] border border-[#3f3a36] rounded-[4px] bg-[#332d29] overflow-hidden"
          >
            {filteredProjects.map((project) => {
              const displayTitle = project.title || project.name;
              const prog = getProjectProgress(project);
              const isActive = sameProject(project.path, activeProject?.path);
              const isTranslating = Boolean(
                translationStatus?.is_running && sameProject(translationStatus.active_project_path, project.path)
              );

              return (
                <article
                  key={project.path}
                  data-testid="library-list-row"
                  data-project-path={project.path}
                  data-active={isActive ? 'true' : 'false'}
                  className={`flex flex-col sm:flex-row sm:items-center justify-between gap-3 p-3 transition-colors hover:bg-[#383330] ${
                    isActive ? 'bg-[#383330]/90' : ''
                  }`}
                >
                  <div className="flex items-center gap-3 min-w-0 flex-1">
                    <button
                      type="button"
                      onClick={() => onOpenProject(project.path, 'studio')}
                      aria-label={`Open ${displayTitle} in Studio`}
                      className="shrink-0 cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-[#dad2c1] rounded-[3px]"
                    >
                      {renderCover(project, true)}
                    </button>

                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex items-center gap-2 flex-wrap">
                        <button
                          type="button"
                          onClick={() => onOpenProject(project.path, 'studio')}
                          className="text-left text-sm font-medium text-[#f7f5f0] hover:text-[#dad2c1] break-words cursor-pointer"
                        >
                          {displayTitle}
                        </button>
                        {isActive && (
                          <span className="px-1.5 py-0.5 rounded-[2px] bg-[#f7f5f0] text-[#2b2622] text-[10px] font-mono font-semibold">
                            ACTIVE
                          </span>
                        )}
                        {isTranslating && (
                          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[2px] bg-amber-950/90 text-amber-200 border border-amber-500/50 text-[10px] font-mono">
                            <Loader2 className="w-2.5 h-2.5 animate-spin" />
                            <span>
                              Translating{translationStatus?.active_chapter ? ` Ch.${translationStatus.active_chapter}` : ''}
                            </span>
                          </span>
                        )}
                      </div>

                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[#aea69c] font-mono">
                        <span>{formatLanguageRoute(project)}</span>
                        <span className="capitalize">{project.genre || 'general'}</span>
                        <span>
                          {prog.raw > 0
                            ? `${prog.translated} / ${prog.raw} ch (${prog.pct}%)`
                            : 'No chapters yet'}
                        </span>
                      </div>

                      {prog.raw > 0 && (
                        <div className="max-w-xs h-1 bg-[#2b2622] rounded-full overflow-hidden">
                          <div
                            className={`h-full ${prog.status === 'completed' ? 'bg-emerald-400' : 'bg-[#dad2c1]'}`}
                            style={{ width: `${prog.pct}%` }}
                          />
                        </div>
                      )}
                    </div>
                  </div>

                  <div className="flex items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      onClick={() => onOpenProject(project.path, 'studio')}
                      aria-label={`Studio for ${displayTitle}`}
                      className="btn-secondary text-xs py-1 px-2.5"
                    >
                      <Play className="w-3 h-3 fill-current" />
                      <span>Studio</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => onOpenProject(project.path, 'reader')}
                      aria-label={`Read ${displayTitle}`}
                      className="btn-secondary text-xs py-1 px-2.5"
                    >
                      <BookOpen className="w-3 h-3" />
                      <span>Read</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => onOpenProject(project.path, 'bible')}
                      aria-label={`Bible for ${displayTitle}`}
                      className="btn-secondary text-xs py-1 px-2.5"
                    >
                      <BookMarked className="w-3 h-3" />
                      <span>Bible</span>
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </div>
    </main>
  );
};
