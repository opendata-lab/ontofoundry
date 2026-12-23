import { Tabs, type TabsProps } from "antd";
import type { ReactNode } from "react";
import { PageHeader } from "../PageHeader";

/** Page categories share the white title band and retain Ant Design panels. */
export function PageTabs({ title, note, breadcrumb, actions, ...tabs }: {
  title: ReactNode;
  note?: ReactNode;
  breadcrumb?: ReactNode;
  actions?: ReactNode;
} & Pick<TabsProps, "activeKey" | "onChange" | "items">) {
  return (
    <Tabs
      {...tabs}
      className="page-tabs min-h-0 flex-1"
      renderTabBar={(props, DefaultTabBar) => (
        <PageHeader title={title} note={note} breadcrumb={breadcrumb} tabBar={<DefaultTabBar {...props} className="mb-0 px-5 before:border-0" />}>
          {actions}
        </PageHeader>
      )}
    />
  );
}
