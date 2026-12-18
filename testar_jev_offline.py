"""[EXPERIMENTO JEV] Teste offline: manda PDFs já baixados para o JEV, sem portal.

Uso (cada PDF com a resposta esperada depois de "::"):
    python testar_jev_offline.py "downloads32/<arquivo>.pdf::ignorar" "downloads32/<arquivo>.pdf::baixar"
Opções:
    --repetir N   chama o JEV N vezes por PDF (checar consistência). Default 1.

O nome da paciente (para anonimizar) vem do nome do arquivo (antes do 1º "-").
Respeita JEV_DRY_RUN=1 (não chama a API; só grava o texto em jev_amostras/).
Resultados em reports/jev_resultados.jsonl (decisao_regras = gabarito informado aqui).
"""
import os
import sys
import argparse

from pypdf import PdfReader

import classificador_jev
from classificador_jev import classificar_laudo


def texto_pdf(caminho: str) -> str:
    return "\n".join((pg.extract_text() or "") for pg in PdfReader(caminho).pages)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("casos", nargs="+", help='"caminho.pdf::baixar|ignorar"')
    ap.add_argument("--repetir", type=int, default=1)
    args = ap.parse_args()

    acertos = total = 0
    for caso in args.casos:
        caminho, _, esperado = caso.rpartition("::")
        esperado = esperado.strip().lower()
        if not caminho or esperado not in ("baixar", "ignorar"):
            sys.exit(f"caso invalido (use caminho.pdf::baixar|ignorar): {caso}")
        nome_paciente = os.path.basename(caminho).split("-")[0]
        texto = texto_pdf(caminho)
        for rodada in range(1, args.repetir + 1):
            classificador_jev._cache.clear()  # repetir = perguntar de novo de verdade
            res = classificar_laudo(
                texto, nome_paciente=nome_paciente, cpf="",
                nome_exame=f"offline#{rodada}", decisao_regras=esperado,
                motivo_regras="gabarito offline")
            if res["decisao"] is None:
                continue  # dry-run / erro: já impresso pelo classificar_laudo
            total += 1
            ok = res["decisao"] == esperado
            acertos += ok
            print(f"  {'ACERTO' if ok else 'ERRO  '} esperado={esperado} jev={res['decisao']}"
                  f" | {res['motivo']}")
    if total:
        print(f"\nResultado: {acertos}/{total} corretos")


if __name__ == "__main__":
    main()
