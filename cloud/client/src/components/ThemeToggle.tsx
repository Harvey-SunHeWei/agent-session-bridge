import React from 'react';
import { Monitor, Moon, Sun } from 'lucide-react';
import { Button } from '@client/src/components/ui/button';
import { useTheme, type ThemePreference } from '@client/src/hooks/use-theme';

const THEME_LABELS: Record<ThemePreference, string> = {
  system: '跟随系统',
  dark: '深色模式',
  light: '浅色模式',
};

const ThemeToggle: React.FC = () => {
  const { preference, cyclePreference } = useTheme();
  const label = THEME_LABELS[preference];

  return (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      onClick={cyclePreference}
      aria-label={`切换主题（当前：${label}）`}
      title={`主题：${label}（点击切换）`}
      className="h-8 w-8 rounded-full text-muted-foreground hover:bg-secondary hover:text-foreground"
    >
      {preference === 'dark' ? (
        <Moon className="h-4 w-4" />
      ) : preference === 'light' ? (
        <Sun className="h-4 w-4" />
      ) : (
        <Monitor className="h-4 w-4" />
      )}
    </Button>
  );
};

export default ThemeToggle;
