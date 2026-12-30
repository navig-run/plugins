// Print the exact card HTML the Worker will send, so the preview is the real thing.
import { telegramCard, telegramButtons } from "../src/triage.js";

const meta = {
  alias: "contact",
  from_name: "Edenred-Lettre",
  from_addr: "no-reply@edenred.fr",
  subject: "Edenred | Ticket Restaurant · Exonérations, attribution, plafonds : faites le point avant fin 2026",
  tags: ["contact", "facture", "echeance"],
  snippet: "Bonjour, À l'approche de la fin d'année, c'est le moment de vérifier que votre dispositif titres-restaurant est toujours adapté à vos…",
  attachments: 0,
  size: 45210,
  spf: "pass",
  dkim: "pass",
  dmarc: "pass",
  message_id: "<CACsample@edenred.fr>",
};

process.stdout.write(JSON.stringify({ html: telegramCard(meta), buttons: telegramButtons(meta) }));
