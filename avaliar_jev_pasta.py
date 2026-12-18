"""[EXPERIMENTO JEV] Avalia o JEV numa pasta de downloads de uma execução.

Uso:
    python avaliar_jev_pasta.py downloads32 --n 50 --seed 42

- Lê os PDFs, descarta cópias do mesmo laudo (texto idêntico após normalizar).
- Amostra N laudos: TODOS os "suspeitos" (as regras ignorariam, têm marcador de
  carta, ou o título não é reconhecido como exame válido) + aleatórios até N.
- Chama o JEV 1x por laudo (texto anonimizado) e compara com as regras atuais.
- Grava jev_avaliacao_<pasta>.csv SEM nome de paciente (id sequencial + nome do
  card + título anonimizado).
"""
import os
import csv
import glob
import random
import argparse

from pypdf import PdfReader

from core import (_texto_indica_skip, _laudo_tem_titulo_valido, _laudo_eh_ressonancia,
                  _titulo_laudo_principal, _normalizar_laudo)
from classificador_jev import classificar_laudo, anonimizar


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pasta")
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    laudos, vistos = [], set()
    for p in sorted(glob.glob(os.path.join(args.pasta, "*.pdf"))):
        try:
            txt = "\n".join((pg.extract_text() or "") for pg in PdfReader(p).pages)
        except Exception:
            continue
        chave = _normalizar_laudo(txt)
        if not chave or chave in vistos:
            continue
        vistos.add(chave)
        base = os.path.basename(p)[:-4]
        paciente, _, resto = base.partition("-")
        card = resto.rsplit("-", 3)[0]  # tira a data de download do fim
        marc = _texto_indica_skip(txt)
        valido = _laudo_tem_titulo_valido(txt)
        rm = _laudo_eh_ressonancia(txt)
        if marc and not valido:
            dec, mot = "ignorar", "marcador (carta/procedimento)"
        elif rm:
            dec, mot = "ignorar", "ressonancia"
        else:
            dec, mot = "baixar", ""
        titulo = _titulo_laudo_principal(anonimizar(txt, paciente))
        titulo = titulo.split("RADIOLOGIA")[-1].strip()[:90]
        laudos.append(dict(txt=txt, paciente=paciente, card=card, titulo=titulo,
                           regras=dec, motivo_regras=mot, marcador=marc,
                           titulo_valido=valido, suspeito=(marc or not valido or rm)))

    suspeitos = [l for l in laudos if l["suspeito"]]
    resto = [l for l in laudos if not l["suspeito"]]
    random.Random(args.seed).shuffle(resto)
    amostra = (suspeitos + resto)[:args.n]
    print(f"{len(laudos)} laudos distintos na pasta; {len(suspeitos)} suspeitos; amostra={len(amostra)}")

    saida = f"jev_avaliacao_{os.path.basename(os.path.normpath(args.pasta))}.csv"
    with open(saida, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["id", "card", "titulo_laudo", "suspeito", "regras", "motivo_regras",
                    "jev", "p_laudo_valido", "p_procedimento", "p_outra_modalidade",
                    "concorda", "latencia_ok"])
        for i, l in enumerate(amostra, 1):
            res = classificar_laudo(l["txt"], nome_paciente=l["paciente"], cpf="",
                                    nome_exame=f"aval#{i} {l['card']}",
                                    decisao_regras=l["regras"], motivo_regras=l["motivo_regras"])
            pr = res["probs"] or {}
            w.writerow([i, l["card"], l["titulo"], int(l["suspeito"]), l["regras"],
                        l["motivo_regras"], res["decisao"] or res["erro"],
                        pr.get("laudo_valido"), pr.get("eh_procedimento"),
                        pr.get("eh_outra_modalidade"),
                        int(res["decisao"] == l["regras"]) if res["decisao"] else "",
                        int(res["ok"])])
    print(f"CSV: {saida}")


if __name__ == "__main__":
    main()
