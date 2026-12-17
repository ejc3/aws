// Stands in until ejc3/constellation deploys the receipt parser (apps/lights-receipts, .github/workflows/lights-receipts.yml).
// Terraform creates the function with this file (index.handler, as the bundle) and then leaves its code alone.
export const handler = async () => {
  throw new Error("lights-receipts: no code deployed yet");
};
