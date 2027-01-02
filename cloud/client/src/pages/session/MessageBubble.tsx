import React, { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import dayjs from 'dayjs';
import { toast } from 'sonner';
import type { Options } from 'react-markdown';
import {
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Copy,
  Film,
  Image as ImageIcon,
  Laptop,
  Loader2,
  Smartphone,
  Wrench,
  X,
} from 'lucide-react';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@client/src/components/ui/collapsible';
import { Markdown } from '@client/src/components/ui/markdown';
import type {
  BridgeMessageView,
  MessageMediaItem,
  ToolCallItem,
} from '@shared/api.interface';

export interface MessageBubbleProps {
  message: BridgeMessageView;
}

const SAFE_DISALLOWED_ELEMENTS: string[] = ['img'];
const SAFE_MEDIA_DATA_URL_RE =
  /^data:image\/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+=*$/;

function isSafeMediaItem(item: MessageMediaItem): boolean {
  return (
    Boolean(item?.dataUrl) &&
    SAFE_MEDIA_DATA_URL_RE.test(item.dataUrl) &&
    item.dataUrl.startsWith(`data:${item.mimeType};base64,`)
  );
}

function formatMediaTimestamp(sec?: number): string {
  if (typeof sec !== 'number' || !Number.isFinite(sec) || sec < 0) {
    return '0:00';
  }
  const total = Math.floor(sec);
  const mins = Math.floor(total / 60);
  const rem = total % 60;
  return `${mins}:${rem.toString().padStart(2, '0')}`;
}

function safeUrlTransform(url: string): string {
  const trimmed = url.trim();
  if (/^https?:\/\//i.test(trimmed)) {
    return trimmed;
  }
  return '';
}

function extractTextFromNode(node: React.ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') {
    return String(node);
  }
  if (Array.isArray(node)) {
    return node.map((item: React.ReactNode) => extractTextFromNode(item)).join('');
  }
  if (React.isValidElement<{ children?: React.ReactNode }>(node)) {
    return extractTextFromNode(node.props.children);
  }
  return '';
}

function extractCodeLanguage(children: React.ReactNode): string {
  const firstChild = Array.isArray(children) ? children[0] : children;
  if (React.isValidElement<{ className?: string }>(firstChild)) {
    const cls = firstChild.props.className ?? '';
    const match = /language-([A-Za-z0-9_+-]+)/.exec(cls);
    if (match) {
      return match[1];
    }
  }
  return 'code';
}

const CodeBlock: React.FC<{ children?: React.ReactNode }> = ({ children }) => {
  const [copied, setCopied] = useState<boolean>(false);
  const timerRef = useRef<number | null>(null);
  const language = extractCodeLanguage(children);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  const handleCopy = () => {
    const raw = extractTextFromNode(children).replace(/\n$/, '');
    if (!raw) {
      return;
    }
    const markCopied = () => {
      setCopied(true);
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
      timerRef.current = window.setTimeout(() => {
        setCopied(false);
        timerRef.current = null;
      }, 1800);
    };
    const fallbackCopy = (): boolean => {
      if (typeof document === 'undefined') {
        return false;
      }
      const ta = document.createElement('textarea');
      ta.value = raw;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try {
        return document.execCommand('copy');
      } catch {
        return false;
      } finally {
        document.body.removeChild(ta);
      }
    };
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      void navigator.clipboard
        .writeText(raw)
        .then(markCopied)
        .catch(() => {
          if (fallbackCopy()) {
            markCopied();
          } else {
            toast.error('复制失败，请长按代码手动复制');
          }
        });
      return;
    }
    if (fallbackCopy()) {
      markCopied();
    } else {
      toast.error('当前环境不支持一键复制，请长按代码手动复制');
    }
  };

  return (
    <div className="my-2.5 w-full overflow-hidden rounded-xl border border-slate-800/80 bg-[#14171f] text-slate-100 shadow-xs">
      <div className="flex items-center justify-between border-b border-slate-800/90 bg-[#1b202b] px-3 py-1.5 text-[11px] text-slate-400">
        <span className="font-mono font-medium uppercase tracking-wider">{language}</span>
        <button
          type="button"
          onClick={handleCopy}
          aria-label="复制代码"
          className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] text-slate-300 transition-colors hover:bg-slate-700/70 hover:text-white"
        >
          {copied ? (
            <>
              <Check className="h-3 w-3 text-emerald-400" />
              <span className="text-emerald-400">已复制</span>
            </>
          ) : (
            <>
              <Copy className="h-3 w-3" />
              <span>复制</span>
            </>
          )}
        </button>
      </div>
      <div className="w-full overflow-x-auto">
        <pre className="m-0 bg-transparent px-3.5 py-3 font-mono text-[12px] leading-relaxed text-slate-100">
          {children}
        </pre>
      </div>
    </div>
  );
};

const safeMarkdownComponents: NonNullable<Options['components']> = {
  a: ({ href, children, ...props }) => {
    const safeHref = typeof href === 'string' ? safeUrlTransform(href) : '';
    if (!safeHref) {
      return <span className="underline decoration-dotted">{children}</span>;
    }
    return (
      <a
        {...props}
        href={safeHref}
        target="_blank"
        rel="noopener noreferrer"
        className="break-all font-medium text-primary underline decoration-primary/40 underline-offset-2 hover:decoration-primary"
      >
        {children}
      </a>
    );
  },
  pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
  table: ({ children, ...props }) => (
    <div className="my-2.5 w-full overflow-x-auto rounded-xl border border-border/80">
      <table {...props} className="m-0 w-full text-xs">
        {children}
      </table>
    </div>
  ),
};

function summarizeTools(tools: ToolCallItem[]): string {
  const counts = new Map<string, number>();
  for (const t of tools) {
    counts.set(t.name, (counts.get(t.name) ?? 0) + 1);
  }
  const top = Array.from(counts.entries())
    .slice(0, 3)
    .map(([name, cnt]: [string, number]) => (cnt > 1 ? `${name} ×${cnt}` : name));
  return top.join(' · ');
}

function getToolDotClass(status?: string): string {
  const s = (status ?? '').toLowerCase();
  if (s === 'error' || s === 'failed') {
    return 'bg-destructive';
  }
  if (s === 'running' || s === 'pending') {
    return 'bg-primary animate-pulse';
  }
  return 'bg-success';
}

const MediaPreviewGallery: React.FC<{ items: MessageMediaItem[] }> = ({ items }) => {
  const safeItems = useMemo(() => items.filter(isSafeMediaItem), [items]);
  const [lightboxIdx, setLightboxIdx] = useState<number | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const prevFocusRef = useRef<HTMLElement | null>(null);

  const isLightboxOpen =
    lightboxIdx !== null && lightboxIdx >= 0 && lightboxIdx < safeItems.length;

  useEffect(() => {
    if (
      lightboxIdx !== null &&
      (lightboxIdx < 0 || lightboxIdx >= safeItems.length)
    ) {
      setLightboxIdx(null);
    }
  }, [lightboxIdx, safeItems.length]);

  useEffect(() => {
    if (!isLightboxOpen) {
      return;
    }
    prevFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeBtnRef.current?.focus();
    return () => {
      prevFocusRef.current?.focus?.();
      prevFocusRef.current = null;
    };
  }, [isLightboxOpen]);

  useEffect(() => {
    if (!isLightboxOpen) {
      return;
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        setLightboxIdx(null);
      } else if (e.key === 'ArrowLeft' && safeItems.length > 1) {
        e.preventDefault();
        setLightboxIdx((prev: number | null) =>
          prev === null ? null : (prev - 1 + safeItems.length) % safeItems.length,
        );
      } else if (e.key === 'ArrowRight' && safeItems.length > 1) {
        e.preventDefault();
        setLightboxIdx((prev: number | null) =>
          prev === null ? null : (prev + 1) % safeItems.length,
        );
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isLightboxOpen, safeItems.length]);

  if (safeItems.length === 0) {
    return null;
  }

  const imageEntries: Array<{ item: MessageMediaItem; globalIdx: number }> = [];
  const videoGroupOrder: string[] = [];
  const videoGroups = new Map<
    string,
    Array<{ item: MessageMediaItem; globalIdx: number }>
  >();

  safeItems.forEach((item: MessageMediaItem, globalIdx: number) => {
    if (item.kind === 'video_frame') {
      const groupKey = item.sourceVideo || item.name;
      if (!videoGroups.has(groupKey)) {
        videoGroups.set(groupKey, []);
        videoGroupOrder.push(groupKey);
      }
      videoGroups.get(groupKey)?.push({ item, globalIdx });
    } else {
      imageEntries.push({ item, globalIdx });
    }
  });

  const activeItem =
    isLightboxOpen && lightboxIdx !== null ? safeItems[lightboxIdx] ?? null : null;

  const lightboxNode =
    activeItem && lightboxIdx !== null && typeof document !== 'undefined'
      ? createPortal(
          <div
            role="dialog"
            aria-modal="true"
            aria-label={activeItem.name}
            onClick={() => setLightboxIdx(null)}
            className="fixed inset-0 z-50 flex flex-col items-center justify-center bg-black/88 pt-[max(1rem,env(safe-area-inset-top))] pr-[max(1rem,env(safe-area-inset-right))] pb-[max(1rem,env(safe-area-inset-bottom))] pl-[max(1rem,env(safe-area-inset-left))] backdrop-blur-xs"
          >
            <div
              onClick={(e: React.MouseEvent) => e.stopPropagation()}
              className="relative flex h-full max-h-full w-full max-w-3xl flex-col items-center justify-center"
            >
              <div className="mb-2 flex w-full shrink-0 items-center justify-between gap-3 text-xs text-white/90">
                <span className="truncate font-medium">
                  {activeItem.kind === 'video_frame'
                    ? `${activeItem.sourceVideo || activeItem.name} · ${formatMediaTimestamp(activeItem.timestampSec)}`
                    : activeItem.name}
                  {safeItems.length > 1
                    ? ` (${lightboxIdx + 1}/${safeItems.length})`
                    : ''}
                </span>
                <button
                  ref={closeBtnRef}
                  type="button"
                  aria-label="关闭预览"
                  onClick={() => setLightboxIdx(null)}
                  className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-white/15 text-white transition-colors hover:bg-white/25 focus:outline-none focus-visible:ring-2 focus-visible:ring-white/80"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
              <div className="relative flex min-h-0 w-full flex-1 items-center justify-center overflow-hidden">
                {safeItems.length > 1 ? (
                  <button
                    type="button"
                    aria-label="上一张"
                    onClick={() =>
                      setLightboxIdx(
                        (lightboxIdx - 1 + safeItems.length) % safeItems.length,
                      )
                    }
                    className="absolute left-2 z-10 flex h-9 w-9 items-center justify-center rounded-full bg-black/60 text-white hover:bg-black/80"
                  >
                    <ChevronLeft className="h-5 w-5" />
                  </button>
                ) : null}
                <img
                  src={activeItem.dataUrl}
                  alt={activeItem.name}
                  className="max-h-full max-w-full rounded-xl object-contain shadow-2xl"
                />
                {safeItems.length > 1 ? (
                  <button
                    type="button"
                    aria-label="下一张"
                    onClick={() => setLightboxIdx((lightboxIdx + 1) % safeItems.length)}
                    className="absolute right-2 z-10 flex h-9 w-9 items-center justify-center rounded-full bg-black/60 text-white hover:bg-black/80"
                  >
                    <ChevronRight className="h-5 w-5" />
                  </button>
                ) : null}
              </div>
            </div>
          </div>,
          document.body,
        )
      : null;

  return (
    <div className="space-y-2.5 pt-1">
      {imageEntries.length > 0 ? (
        <div
          className={`grid gap-2 ${imageEntries.length === 1 ? 'grid-cols-1' : 'grid-cols-2'}`}
        >
          {imageEntries.map(({ item, globalIdx }) => (
            <button
              key={`${item.name}-${globalIdx}`}
              type="button"
              onClick={() => setLightboxIdx(globalIdx)}
              aria-label={`预览图片 ${item.name}`}
              className="group relative overflow-hidden rounded-xl border border-border/75 bg-secondary/40 text-left transition-all hover:border-primary/45 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary/40"
            >
              <img
                src={item.dataUrl}
                alt={item.name}
                loading="lazy"
                className="max-h-56 w-full object-cover transition-transform duration-200 group-hover:scale-[1.02]"
              />
              <div className="flex items-center gap-1.5 border-t border-border/60 bg-background/85 px-2 py-1 text-[10px] text-muted-foreground">
                <ImageIcon className="h-3 w-3 shrink-0 text-primary/80" />
                <span className="truncate">{item.name}</span>
              </div>
            </button>
          ))}
        </div>
      ) : null}

      {videoGroupOrder.map((videoName: string) => {
        const frames = videoGroups.get(videoName) ?? [];
        return (
          <div
            key={videoName}
            className="overflow-hidden rounded-xl border border-border/75 bg-secondary/35 p-2"
          >
            <div className="mb-1.5 flex items-center justify-between gap-2 px-0.5 text-[11px] text-muted-foreground">
              <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-foreground">
                <Film className="h-3.5 w-3.5 shrink-0 text-primary" />
                <span className="truncate">{videoName}</span>
              </span>
              <span className="shrink-0 rounded-full bg-background/80 px-1.5 py-0.5 text-[10px]">
                {frames.length} 关键帧
              </span>
            </div>
            <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-4">
              {frames.map(({ item, globalIdx }) => (
                <button
                  key={`${item.name}-${globalIdx}`}
                  type="button"
                  onClick={() => setLightboxIdx(globalIdx)}
                  aria-label={`预览视频关键帧 ${item.name}`}
                  className="group relative overflow-hidden rounded-lg border border-border/60 bg-black/80 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary/40"
                >
                  <img
                    src={item.dataUrl}
                    alt={item.name}
                    loading="lazy"
                    className="aspect-video w-full object-cover transition-transform duration-200 group-hover:scale-105"
                  />
                  <span className="absolute right-1 bottom-1 rounded bg-black/75 px-1.5 py-0.5 font-mono text-[9px] text-white">
                    {formatMediaTimestamp(item.timestampSec)}
                  </span>
                </button>
              ))}
            </div>
          </div>
        );
      })}

      {lightboxNode}
    </div>
  );
};

const MessageBubble: React.FC<MessageBubbleProps> = ({ message }) => {
  const [toolsOpen, setToolsOpen] = useState<boolean>(false);

  const timeLabel = dayjs(message.sourceCreatedAt).isValid()
    ? dayjs(message.sourceCreatedAt).format('HH:mm:ss')
    : '';

  if (message.role === 'user') {
    return (
      <div className="flex min-w-0 flex-col items-end">
        <div className="mobile-landscape-bubble-user max-w-[86%] rounded-[20px] rounded-br-md bg-primary px-4 py-2.5 text-sm leading-relaxed text-primary-foreground shadow-xs">
          <p className="whitespace-pre-wrap break-words">{message.contentMd}</p>
        </div>
        <div className="mobile-landscape-bubble-meta mt-1.5 flex flex-wrap items-center justify-end gap-1.5 px-1 text-[11px] text-muted-foreground">
          {message.origin === 'mobile' ? (
            <span className="inline-flex items-center gap-0.5 font-medium text-primary/90">
              <Smartphone className="h-3 w-3" />
              移动端
            </span>
          ) : (
            <span className="inline-flex items-center gap-0.5">
              <Laptop className="h-3 w-3" />
              电脑端
            </span>
          )}
          {timeLabel ? <span className="opacity-80">{timeLabel}</span> : null}
        </div>
      </div>
    );
  }

  if (message.role === 'system') {
    const isMultilineOrLong =
      message.contentMd.includes('\n') || message.contentMd.length > 80;
    return (
      <div className="flex min-w-0 justify-center">
        <div
          className={`max-w-[92%] border border-border/70 bg-secondary/70 text-[11px] text-muted-foreground ${
            isMultilineOrLong
              ? 'rounded-2xl px-3.5 py-2 leading-relaxed'
              : 'rounded-full px-3.5 py-1'
          }`}
        >
          <p
            className={`whitespace-pre-wrap break-words ${
              isMultilineOrLong ? 'text-left' : 'text-center'
            }`}
          >
            {message.contentMd}
          </p>
        </div>
      </div>
    );
  }

  const hasTools = message.tools.length > 0;
  const hasContent = message.contentMd.trim().length > 0;
  const isStreaming = message.status === 'streaming';

  return (
    <div className="flex min-w-0 flex-col items-start">
      <div className="mobile-landscape-bubble-assistant w-full max-w-[96%] min-w-0 space-y-2.5 rounded-[20px] rounded-bl-md border border-border/75 bg-card px-4 py-3.5 shadow-xs">
        {hasTools ? (
          <Collapsible open={toolsOpen} onOpenChange={setToolsOpen}>
            <CollapsibleTrigger asChild>
              <button
                type="button"
                aria-label={toolsOpen ? '收起工具调用详情' : '展开工具调用详情'}
                className="flex w-full items-center justify-between gap-2 rounded-xl border border-border/70 bg-secondary/55 px-3 py-2 text-left text-xs text-muted-foreground transition-colors hover:bg-secondary/90"
              >
                <span className="flex min-w-0 items-center gap-2">
                  <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-md bg-primary/12 text-primary">
                    <Wrench className="h-3 w-3" />
                  </span>
                  <span className="shrink-0 font-medium text-foreground">
                    工具执行 {message.tools.length} 步
                  </span>
                  <span className="truncate font-mono text-[11px] text-muted-foreground">
                    {summarizeTools(message.tools)}
                  </span>
                </span>
                {toolsOpen ? (
                  <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                )}
              </button>
            </CollapsibleTrigger>
            <CollapsibleContent className="mt-2.5">
              <div className="ml-2.5 space-y-2.5 border-l-2 border-border/70 pl-3.5">
                {message.tools.map((tool: ToolCallItem, idx: number) => (
                  <div
                    key={`${tool.name}-${idx}`}
                    className="relative rounded-xl border border-border/60 bg-secondary/35 px-3 py-2 text-xs"
                  >
                    <span
                      aria-hidden="true"
                      className={`absolute top-3 -left-[21px] h-2.5 w-2.5 rounded-full ring-2 ring-card ${getToolDotClass(tool.status)}`}
                    />
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono text-[11px] font-semibold text-foreground">
                        {tool.name}
                      </span>
                      {tool.status ? (
                        <span className="shrink-0 rounded-full bg-background/80 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                          {tool.status}
                        </span>
                      ) : null}
                    </div>
                    {tool.summary ? (
                      <p className="mt-1 break-words font-mono text-[11px] leading-relaxed text-muted-foreground">
                        {tool.summary}
                      </p>
                    ) : null}
                    {tool.outputPreview ? (
                      <pre className="mt-1.5 max-h-40 overflow-x-auto whitespace-pre-wrap break-words rounded-lg border border-slate-800/60 bg-[#14171f] p-2.5 font-mono text-[11px] leading-relaxed text-slate-200">
                        {tool.outputPreview}
                      </pre>
                    ) : null}
                  </div>
                ))}
              </div>
            </CollapsibleContent>
          </Collapsible>
        ) : null}

        {hasContent ? (
          <div className="min-w-0 text-sm leading-relaxed text-foreground">
            <Markdown
              className="prose-sm break-words [&_:not(pre)>code]:rounded-md [&_:not(pre)>code]:bg-secondary [&_:not(pre)>code]:px-1.5 [&_:not(pre)>code]:py-0.5 [&_:not(pre)>code]:font-mono [&_:not(pre)>code]:text-[12px] [&_:not(pre)>code]:font-normal [&_:not(pre)>code]:break-words [&_:not(pre)>code]:before:content-none [&_:not(pre)>code]:after:content-none [&_p:first-child]:mt-0 [&_p:last-child]:mb-0"
              disallowedElements={SAFE_DISALLOWED_ELEMENTS}
              urlTransform={safeUrlTransform}
              components={safeMarkdownComponents}
            >
              {message.contentMd}
            </Markdown>
          </div>
        ) : isStreaming ? (
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin text-primary" />
            <span>正在生成回复...</span>
          </div>
        ) : null}

        {message.media && message.media.length > 0 ? (
          <MediaPreviewGallery items={message.media} />
        ) : null}

        {message.truncated ? (
          <p className="rounded-lg bg-warning/10 px-2.5 py-1 text-[11px] text-warning">
            输出较长已自动截断，完整内容可回到电脑端查看
          </p>
        ) : null}
      </div>

      <div className="mobile-landscape-bubble-meta mt-1.5 flex flex-wrap items-center gap-2 px-1 text-[11px] text-muted-foreground">
        {isStreaming ? (
          <span className="inline-flex items-center gap-1 font-medium text-primary">
            <Loader2 className="h-3 w-3 animate-spin" />
            输出中
          </span>
        ) : message.status === 'canceled' ? (
          <span className="font-medium text-warning">已中止</span>
        ) : message.status === 'error' ? (
          <span className="font-medium text-destructive">执行异常</span>
        ) : null}
        {timeLabel ? <span className="opacity-80">{timeLabel}</span> : null}
      </div>
    </div>
  );
};

export default React.memo(MessageBubble);
