import { useCallback, useEffect, useState } from 'react';

export type ThemePreference = 'system' | 'light' | 'dark';

const STORAGE_KEY = 'agent-bridge-theme';
const THEME_SYNC_EVENT = 'agent-bridge-theme-change';

function readSavedPreference(): ThemePreference {
  if (typeof window === 'undefined') {
    return 'system';
  }
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw === 'light' || raw === 'dark' || raw === 'system') {
      return raw;
    }
  } catch {
    // 隐私模式或受限 WebView 下忽略存储读写错误
  }
  return 'system';
}

function getSystemPrefersDark(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return window.matchMedia('(prefers-color-scheme: dark)').matches;
}

function applyThemeToDocument(pref: ThemePreference): boolean {
  const isDark = pref === 'dark' || (pref === 'system' && getSystemPrefersDark());
  if (typeof document !== 'undefined') {
    document.documentElement.classList.toggle('dark', isDark);
    const color = isDark ? '#161920' : '#f5f7fa';
    const mediaMetas = document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"][media]');
    for (const m of mediaMetas) {
      m.remove();
    }
    const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
    if (meta) {
      meta.content = color;
    } else {
      const created = document.createElement('meta');
      created.name = 'theme-color';
      created.content = color;
      document.head.appendChild(created);
    }
  }
  return isDark;
}

export function useTheme(): {
  preference: ThemePreference;
  resolvedDark: boolean;
  setPreference: (next: ThemePreference) => void;
  cyclePreference: () => void;
} {
  const [preference, setPreferenceState] = useState<ThemePreference>(readSavedPreference);
  const [resolvedDark, setResolvedDark] = useState<boolean>(() =>
    applyThemeToDocument(readSavedPreference()),
  );

  useEffect(() => {
    setResolvedDark(applyThemeToDocument(preference));

    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return;
    }
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const handleMediaChange = () => {
      if (preference === 'system') {
        setResolvedDark(applyThemeToDocument('system'));
      }
    };
    const handleSyncEvent = () => {
      const latest = readSavedPreference();
      setPreferenceState(latest);
      setResolvedDark(applyThemeToDocument(latest));
    };

    mq.addEventListener('change', handleMediaChange);
    window.addEventListener(THEME_SYNC_EVENT, handleSyncEvent);
    return () => {
      mq.removeEventListener('change', handleMediaChange);
      window.removeEventListener(THEME_SYNC_EVENT, handleSyncEvent);
    };
  }, [preference]);

  const setPreference = useCallback((next: ThemePreference) => {
    try {
      window.localStorage.setItem(STORAGE_KEY, next);
    } catch {
      // 忽略受限存储异常
    }
    setPreferenceState(next);
    setResolvedDark(applyThemeToDocument(next));
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new Event(THEME_SYNC_EVENT));
    }
  }, []);

  const cyclePreference = useCallback(() => {
    const order: ThemePreference[] = ['system', 'dark', 'light'];
    const idx = order.indexOf(preference);
    const next = order[(idx + 1) % order.length];
    setPreference(next);
  }, [preference, setPreference]);

  return { preference, resolvedDark, setPreference, cyclePreference };
}
