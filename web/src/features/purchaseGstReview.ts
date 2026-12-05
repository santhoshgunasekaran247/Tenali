export function purchaseGstReviewEnabled(): boolean {
  return import.meta.env.VITE_PURCHASE_GST_REVIEW_ENABLED === "true";
}
