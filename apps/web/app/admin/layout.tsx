'use client';
import { ReactNode, useCallback, useEffect, useState } from 'react';
import { usePathname } from 'next/navigation';
import {
  AdminStatusContext,
  fetchUnifiedAdminStatus,
  INITIAL_ADMIN_STATUS,
  UnifiedAdminStatus,
} from './runtime-status';

export default function AdminLayout({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const [status, setStatus] = useState<UnifiedAdminStatus>(INITIAL_ADMIN_STATUS);

  const refreshStatus = useCallback(async () => {
    const next = await fetchUnifiedAdminStatus();
    setStatus(next);
  }, []);

  useEffect(() => {
    let active = true;
    fetchUnifiedAdminStatus().then((next) => {
      if (active) setStatus(next);
    });
    const timer = setInterval(() => {
      fetchUnifiedAdminStatus().then((next) => {
        if (active) setStatus(next);
      });
    }, 5000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [pathname]);

  return (
    <AdminStatusContext.Provider value={{ status, refreshStatus }}>
      {children}
    </AdminStatusContext.Provider>
  );
}
