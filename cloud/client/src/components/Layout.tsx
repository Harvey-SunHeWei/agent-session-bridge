import React from 'react';
import { Outlet } from 'react-router-dom';
import { useTheme } from '@client/src/hooks/use-theme';

const Layout: React.FC = () => {
  useTheme();

  return (
    <div className="min-h-dvh w-full bg-background text-foreground antialiased transition-colors duration-200 md:bg-muted/60">
      <Outlet />
    </div>
  );
};

export default Layout;
