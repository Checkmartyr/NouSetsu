import React, { useEffect, useMemo, useState } from 'react';
import { ImageOff, Maximize2, X } from 'lucide-react';
import { API_BASE } from '../services/apiBase';

export type ChapterRendererVariant =
  | 'reader'
  | 'reader-raw'
  | 'studio-translated'
  | 'studio-raw';

export interface ChapterContentRendererProps {
  text: string;
  projectPath: string | null;
  folder?: string | null;
  variant?: ChapterRendererVariant;
  className?: string;
}

interface ParsedImageToken {
  raw: string;
  alt: string;
  src: string;
  title?: string;
}

interface LightboxImage {
  url: string;
  alt: string;
  rawSrc: string;
  title?: string;
}

const IMAGE_TOKEN_RE = /!\[([^\]]*)\]\(([^)\r\n]+)\)|<img\b[^>]*>/gi;
const MD_TITLE_SUFFIX_RE = /^(.*?)\s+("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')$/;
const HTML_SRC_RE = /\bsrc\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))/i;
const HTML_ALT_RE = /\balt\s*=\s*(?:"([^"]*)"|'([^']*)')/i;
const HTML_TITLE_RE = /\btitle\s*=\s*(?:"([^"]*)"|'([^']*)')/i;
const SAFE_DATA_IMAGE_RE = /^data:image\/(?:png|jpeg|jpg|gif|webp|avif|bmp|svg\+xml);base64,/i;
const PROTOCOL_PREFIX_RE = /^[a-zA-Z][a-zA-Z0-9+.-]*:/;

function parseMarkdownTarget(rawTarget: string): { src: string; title?: string } {
  let target = rawTarget.trim();
  let title: string | undefined;
  const titleMatch = target.match(MD_TITLE_SUFFIX_RE);
  if (titleMatch) {
    target = titleMatch[1].trim();
    title = titleMatch[2].slice(1, -1);
  }
  if (target.startsWith('<') && target.endsWith('>') && target.length >= 2) {
    target = target.slice(1, -1).trim();
  }
  return { src: target, title };
}

function parseImageMatch(match: RegExpExecArray): ParsedImageToken | null {
  const raw = match[0];
  if (raw.startsWith('![')) {
    const alt = (match[1] || '').trim();
    const { src, title } = parseMarkdownTarget(match[2] || '');
    if (!src) return null;
    return { raw, alt, src, title };
  }
  const srcM = raw.match(HTML_SRC_RE);
  const src = (srcM?.[1] || srcM?.[2] || srcM?.[3] || '').trim();
  if (!src) return null;
  const altM = raw.match(HTML_ALT_RE);
  const alt = (altM?.[1] ?? altM?.[2] ?? '').trim();
  const titleM = raw.match(HTML_TITLE_RE);
  const title = (titleM?.[1] ?? titleM?.[2])?.trim();
  return { raw, alt, src, title };
}

export function resolveChapterImageUrl(
  rawSrc: string,
  projectPath: string | null,
  folder?: string | null
): { url: string | null; isExternal: boolean } {
  let cleaned = (rawSrc || '').trim();
  if (cleaned.startsWith('<') && cleaned.endsWith('>') && cleaned.length >= 2) {
    cleaned = cleaned.slice(1, -1).trim();
  }
  if (!cleaned) return { url: null, isExternal: false };

  if (/^https?:\/\//i.test(cleaned)) {
    return { url: cleaned, isExternal: true };
  }
  if (SAFE_DATA_IMAGE_RE.test(cleaned)) {
    return { url: cleaned, isExternal: false };
  }
  // Reject unsafe schemes (javascript:, file:, vbscript:, non-image data:, etc.)
  if (PROTOCOL_PREFIX_RE.test(cleaned)) {
    return { url: null, isExternal: false };
  }

  // Normalize relative local asset paths (assets/foo.jpg, ./assets/foo.jpg, ../assets/foo.jpg)
  const normalized = cleaned.replace(/\\/g, '/');
  const segments = normalized
    .split('/')
    .map((s) => s.trim())
    .filter((s) => s && s !== '.' && s !== '..');
  if (segments.length === 0) return { url: null, isExternal: false };

  // Strip leading `assets/` so `/api/project/assets/{filename}` receives the clean asset path
  const pathSegments =
    segments[0].toLowerCase() === 'assets' && segments.length > 1
      ? segments.slice(1)
      : segments;

  const encodedPath = pathSegments.map((seg) => encodeURIComponent(seg)).join('/');
  const params = new URLSearchParams();
  if (projectPath) params.set('project_path', projectPath);
  if (folder) params.set('folder', folder);
  const qs = params.toString() ? `?${params.toString()}` : '';

  return {
    url: `${API_BASE}/api/project/assets/${encodedPath}${qs}`,
    isExternal: false,
  };
}

export function countChapterWords(text: string): number {
  if (!text) return 0;
  const cleaned = text.replace(IMAGE_TOKEN_RE, ' ').trim();
  if (!cleaned) return 0;
  return cleaned.split(/\s+/).length;
}

const ChapterImageFigure: React.FC<{
  token: ParsedImageToken;
  projectPath: string | null;
  folder?: string | null;
  isRaw: boolean;
  onZoom: (img: LightboxImage) => void;
}> = ({ token, projectPath, folder, isRaw, onZoom }) => {
  const { url, isExternal } = useMemo(
    () => resolveChapterImageUrl(token.src, projectPath, folder),
    [token.src, projectPath, folder]
  );
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
  }, [url]);

  const meaningfulAlt =
    token.alt &&
    !['illustration', 'image', 'img'].includes(token.alt.trim().toLowerCase())
      ? token.alt.trim()
      : '';

  if (!url || failed) {
    return (
      <figure
        data-chapter-image-fallback="true"
        data-image-src={token.src}
        className="my-5 mx-auto max-w-xl rounded-[4px] border border-dashed border-current/25 bg-black/10 px-4 py-3 text-center"
      >
        <div className="flex items-center justify-center gap-2 text-xs opacity-75">
          <ImageOff className="w-4 h-4 shrink-0" />
          <span>Image unavailable: {token.alt || 'Illustration'}</span>
        </div>
        <div className="mt-1 font-mono text-[11px] opacity-55 break-all">{token.src}</div>
      </figure>
    );
  }

  return (
    <figure
      data-chapter-image="true"
      className={isRaw ? 'my-4 flex flex-col items-start gap-1.5' : 'my-6 flex flex-col items-center gap-2'}
    >
      <button
        type="button"
        onClick={() =>
          onZoom({
            url,
            alt: token.alt || 'Illustration',
            rawSrc: token.src,
            title: token.title,
          })
        }
        aria-label={`View full size image: ${token.alt || token.src}`}
        className="group relative inline-block max-w-full rounded-[4px] overflow-hidden border border-current/15 bg-black/15 cursor-zoom-in focus:outline-none focus-visible:ring-2 focus-visible:ring-amber-400"
      >
        <img
          src={url}
          alt={token.alt || 'Illustration'}
          title={token.title || token.alt || undefined}
          loading="lazy"
          referrerPolicy={isExternal ? 'no-referrer' : undefined}
          onError={() => setFailed(true)}
          className={
            isRaw
              ? 'block max-h-72 max-w-full w-auto object-contain'
              : 'block max-h-[72vh] max-w-full w-auto object-contain mx-auto'
          }
        />
        <span className="pointer-events-none absolute top-2 right-2 rounded-[3px] bg-black/65 text-white p-1 opacity-0 group-hover:opacity-100 transition-opacity">
          <Maximize2 className="w-3.5 h-3.5" />
        </span>
      </button>
      {isRaw ? (
        <figcaption className="font-mono text-[11px] opacity-60 break-all">
          {token.raw}
        </figcaption>
      ) : meaningfulAlt ? (
        <figcaption className="text-xs opacity-70 italic text-center max-w-2xl">
          {meaningfulAlt}
        </figcaption>
      ) : null}
    </figure>
  );
};

function renderInlineFormatting(text: string, keyPrefix: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  // Match **bold**, __bold__, or *italic* (non-greedy, single-line)
  const inlineRe = /(\*\*[^*\n]+\*\*|__[^_\n]+__|\*(?!\s)[^*\n]+?(?<!\s)\*)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = inlineRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    if (token.startsWith('**') || token.startsWith('__')) {
      nodes.push(
        <strong key={`${keyPrefix}-b-${idx++}`} className="font-semibold">
          {token.slice(2, -2)}
        </strong>
      );
    } else if (token.startsWith('*')) {
      nodes.push(
        <em key={`${keyPrefix}-i-${idx++}`} className="italic">
          {token.slice(1, -1)}
        </em>
      );
    }
    lastIndex = match.index + token.length;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

function renderTextWithInlineImages(
  text: string,
  keyPrefix: string,
  projectPath: string | null,
  folder: string | null | undefined,
  isRaw: boolean,
  onZoom: (img: LightboxImage) => void
): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  const regex = new RegExp(IMAGE_TOKEN_RE.source, 'gi');
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = regex.exec(text)) !== null) {
    if (match.index > lastIndex) {
      const segment = text.slice(lastIndex, match.index);
      nodes.push(
        isRaw ? (
          <React.Fragment key={`${keyPrefix}-t-${idx++}`}>{segment}</React.Fragment>
        ) : (
          <React.Fragment key={`${keyPrefix}-t-${idx++}`}>
            {renderInlineFormatting(segment, `${keyPrefix}-f-${idx}`)}
          </React.Fragment>
        )
      );
    }
    const parsed = parseImageMatch(match);
    if (parsed) {
      nodes.push(
        <ChapterImageFigure
          key={`${keyPrefix}-img-${idx++}`}
          token={parsed}
          projectPath={projectPath}
          folder={folder}
          isRaw={isRaw}
          onZoom={onZoom}
        />
      );
    } else {
      nodes.push(match[0]);
    }
    lastIndex = match.index + match[0].length;
  }

  if (lastIndex < text.length) {
    const tail = text.slice(lastIndex);
    nodes.push(
      isRaw ? (
        <React.Fragment key={`${keyPrefix}-tail`}>{tail}</React.Fragment>
      ) : (
        <React.Fragment key={`${keyPrefix}-tail`}>
          {renderInlineFormatting(tail, `${keyPrefix}-tf`)}
        </React.Fragment>
      )
    );
  }

  return nodes;
}

function isStandaloneImageLine(line: string): ParsedImageToken | null {
  const trimmed = line.trim();
  if (!trimmed) return null;
  const regex = new RegExp(IMAGE_TOKEN_RE.source, 'gi');
  const match = regex.exec(trimmed);
  if (!match || match.index !== 0 || match[0].length !== trimmed.length) {
    return null;
  }
  return parseImageMatch(match);
}

export const ChapterContentRenderer: React.FC<ChapterContentRendererProps> = ({
  text,
  projectPath,
  folder,
  variant = 'reader',
  className = '',
}) => {
  const [lightboxImg, setLightboxImg] = useState<LightboxImage | null>(null);
  const isRaw = variant === 'studio-raw' || variant === 'reader-raw';

  useEffect(() => {
    if (!lightboxImg) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setLightboxImg(null);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [lightboxImg]);

  const renderedBlocks = useMemo(() => {
    if (!text) return null;

    if (isRaw) {
      return (
        <div className={`whitespace-pre-wrap ${className}`}>
          {renderTextWithInlineImages(text, 'raw', projectPath, folder, true, setLightboxImg)}
        </div>
      );
    }

    const lines = text.split(/\r?\n/);
    const elements: React.ReactNode[] = [];
    let paragraphLines: string[] = [];
    let quoteLines: string[] = [];
    let blockIdx = 0;

    const flushParagraph = () => {
      if (paragraphLines.length === 0) return;
      const joined = paragraphLines.join('\n');
      elements.push(
        <p key={`p-${blockIdx++}`} className="mb-4 last:mb-0 whitespace-pre-wrap">
          {renderTextWithInlineImages(joined, `p-${blockIdx}`, projectPath, folder, false, setLightboxImg)}
        </p>
      );
      paragraphLines = [];
    };

    const flushQuote = () => {
      if (quoteLines.length === 0) return;
      const joined = quoteLines.join('\n');
      elements.push(
        <blockquote
          key={`q-${blockIdx++}`}
          className="my-4 pl-4 border-l-2 border-current/30 opacity-90 whitespace-pre-wrap"
        >
          {renderTextWithInlineImages(joined, `q-${blockIdx}`, projectPath, folder, false, setLightboxImg)}
        </blockquote>
      );
      quoteLines = [];
    };

    for (const line of lines) {
      const trimmed = line.trim();

      if (!trimmed) {
        flushQuote();
        flushParagraph();
        continue;
      }

      const standaloneImg = isStandaloneImageLine(line);
      if (standaloneImg) {
        flushQuote();
        flushParagraph();
        elements.push(
          <ChapterImageFigure
            key={`img-${blockIdx++}`}
            token={standaloneImg}
            projectPath={projectPath}
            folder={folder}
            isRaw={false}
            onZoom={setLightboxImg}
          />
        );
        continue;
      }

      if (/^(?:\*{3,}|-{3,}|_{3,})$/.test(trimmed)) {
        flushQuote();
        flushParagraph();
        elements.push(<hr key={`hr-${blockIdx++}`} className="my-6 border-current/20" />);
        continue;
      }

      const headingMatch = trimmed.match(/^(#{1,3})\s+(.+)$/);
      if (headingMatch) {
        flushQuote();
        flushParagraph();
        const level = headingMatch[1].length;
        const headingText = headingMatch[2];
        if (level === 1) {
          elements.push(
            <h1 key={`h1-${blockIdx++}`} className="text-2xl font-bold mb-5 mt-2 leading-snug">
              {renderInlineFormatting(headingText, `h1-${blockIdx}`)}
            </h1>
          );
        } else if (level === 2) {
          elements.push(
            <h2 key={`h2-${blockIdx++}`} className="text-xl font-semibold mb-4 mt-5 leading-snug">
              {renderInlineFormatting(headingText, `h2-${blockIdx}`)}
            </h2>
          );
        } else {
          elements.push(
            <h3 key={`h3-${blockIdx++}`} className="text-lg font-semibold mb-3 mt-4 leading-snug">
              {renderInlineFormatting(headingText, `h3-${blockIdx}`)}
            </h3>
          );
        }
        continue;
      }

      if (trimmed.startsWith('>')) {
        flushParagraph();
        quoteLines.push(trimmed.replace(/^>\s?/, ''));
        continue;
      }

      flushQuote();
      paragraphLines.push(line);
    }

    flushQuote();
    flushParagraph();

    return <div className={className}>{elements}</div>;
  }, [text, isRaw, projectPath, folder, className]);

  return (
    <>
      {renderedBlocks}
      {lightboxImg && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Image preview"
          onClick={() => setLightboxImg(null)}
          className="fixed inset-0 z-50 bg-black/85 backdrop-blur-xs flex flex-col items-center justify-center p-4 sm:p-8"
        >
          <button
            type="button"
            aria-label="Close image preview"
            onClick={() => setLightboxImg(null)}
            className="absolute top-4 right-4 p-2 rounded-full bg-black/60 text-white hover:bg-black/80 cursor-pointer border border-white/20 transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
          <div
            onClick={(e) => e.stopPropagation()}
            className="flex flex-col items-center max-w-[92vw] max-h-[90vh]"
          >
            <img
              src={lightboxImg.url}
              alt={lightboxImg.alt}
              className="max-h-[82vh] max-w-[92vw] w-auto object-contain rounded-[4px] shadow-2xl border border-white/15"
            />
            <div className="mt-3 text-center text-xs text-neutral-200 max-w-2xl">
              {lightboxImg.alt && (
                <div className="font-medium">{lightboxImg.alt}</div>
              )}
              <div className="font-mono text-[11px] text-neutral-400 break-all mt-0.5">
                {lightboxImg.rawSrc}
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  );
};
