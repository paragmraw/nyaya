"use client";

import { usePathname } from "next/navigation";
import Script from "next/script";
import { getRouteMeta, normalizePathname } from "@/lib/nav";
import { SITE } from "@/lib/site";

export default function Breadcrumb() {
  const pathname = usePathname();
  const current = normalizePathname(pathname);

  if (current === "/") return null;

  const homeMeta = getRouteMeta("/");
  const currentMeta = getRouteMeta(current);

  const items = [
    { label: homeMeta.label, href: "/" },
    { label: currentMeta.label, href: current },
  ];

  const breadcrumbSchema = {
    "@context": "https://schema.org",
    "@type": "BreadcrumbList",
    itemListElement: items.map((item, index) => ({
      "@type": "ListItem",
      position: index + 1,
      name: item.label,
      item: `${SITE}${item.href}`,
    })),
  };

  return (
    <Script
      id="breadcrumb-schema"
      type="application/ld+json"
      dangerouslySetInnerHTML={{ __html: JSON.stringify(breadcrumbSchema) }}
      strategy="lazyOnload"
    />
  );
}
