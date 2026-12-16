"use client";

import { ProductImage } from "@/components/ProductTile";
import type { Product } from "@/lib/types";
import Workspace from "./cartremedy";

export default function Storefront() {
  return <Workspace role="shopping" productVisual={product => <ProductImage product={product as Product} className="cr-product-image" />} />;
}
