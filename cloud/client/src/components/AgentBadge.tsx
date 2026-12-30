import React from 'react';
import { AGENT_TYPE_LABELS, type AgentType } from '@shared/api.interface';

export interface AgentVisualStyle {
  pillClassName: string;
  dotClassName: string;
  activeChipClassName: string;
}

const AGENT_STYLES: Record<AgentType, AgentVisualStyle> = {
  agy: {
    pillClassName:
      'border-blue-500/30 bg-blue-500/10 text-blue-700 dark:border-blue-400/30 dark:bg-blue-400/14 dark:text-blue-300',
    dotClassName: 'bg-blue-500 dark:bg-blue-400',
    activeChipClassName:
      'border-blue-500/45 bg-blue-500/14 text-blue-700 shadow-2xs dark:border-blue-400/40 dark:bg-blue-400/18 dark:text-blue-200',
  },
  claude: {
    pillClassName:
      'border-amber-500/35 bg-amber-500/12 text-amber-700 dark:border-amber-400/30 dark:bg-amber-400/14 dark:text-amber-300',
    dotClassName: 'bg-amber-500 dark:bg-amber-400',
    activeChipClassName:
      'border-amber-500/45 bg-amber-500/16 text-amber-800 shadow-2xs dark:border-amber-400/40 dark:bg-amber-400/18 dark:text-amber-200',
  },
  codex: {
    pillClassName:
      'border-emerald-500/35 bg-emerald-500/12 text-emerald-700 dark:border-emerald-400/30 dark:bg-emerald-400/14 dark:text-emerald-300',
    dotClassName: 'bg-emerald-500 dark:bg-emerald-400',
    activeChipClassName:
      'border-emerald-500/45 bg-emerald-500/16 text-emerald-800 shadow-2xs dark:border-emerald-400/40 dark:bg-emerald-400/18 dark:text-emerald-200',
  },
  cursor: {
    pillClassName:
      'border-violet-500/35 bg-violet-500/12 text-violet-700 dark:border-violet-400/30 dark:bg-violet-400/14 dark:text-violet-300',
    dotClassName: 'bg-violet-500 dark:bg-violet-400',
    activeChipClassName:
      'border-violet-500/45 bg-violet-500/16 text-violet-800 shadow-2xs dark:border-violet-400/40 dark:bg-violet-400/18 dark:text-violet-200',
  },
};

export function getAgentVisualStyle(agentType: AgentType): AgentVisualStyle {
  return AGENT_STYLES[agentType] ?? AGENT_STYLES.agy;
}

export interface AgentBadgeProps {
  agentType: AgentType;
  size?: 'xs' | 'sm';
  className?: string;
}

export const AgentBadge: React.FC<AgentBadgeProps> = ({
  agentType,
  size = 'sm',
  className = '',
}) => {
  const style = getAgentVisualStyle(agentType);
  const label = AGENT_TYPE_LABELS[agentType] ?? agentType;
  const sizeClass =
    size === 'xs'
      ? 'gap-1 px-1.5 py-0 text-[10px] leading-4'
      : 'gap-1.5 px-2 py-0.5 text-[10px] leading-4';

  return (
    <span
      className={`inline-flex shrink-0 items-center whitespace-nowrap rounded-full border font-medium tracking-tight ${sizeClass} ${style.pillClassName} ${className}`}
    >
      <span
        aria-hidden="true"
        className={`inline-block h-1.5 w-1.5 shrink-0 rounded-full ${style.dotClassName}`}
      />
      <span>{label}</span>
    </span>
  );
};
