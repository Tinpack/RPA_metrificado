"""[EXPERIMENTO] Classificador de laudo via modelo JEV (TypeSafe API, primitiva Noul).

Substitui (modo "jev") ou acompanha (modo "comparar") a Etapa B do RPA: depois de
abrir o card e ANTES de baixar, o texto do laudo vai — ANONIMIZADO — para o JEV
como `state`, junto com perguntas Noul (sim/não) que carregam as regras de negócio.

Modo é escolhido por CLASSIFICADOR_LAUDO em config.py:
  regras   -> comportamento original, o JEV nem é chamado
  comparar -> chama o JEV e loga, mas quem decide continua sendo a regra
  jev      -> o JEV decide; se a chamada falhar ou ficar incerto, cai nas regras

Decisão: só a pergunta `laudo_valido` decide (prob. de "sim" >= JEV_LIMIAR_SIM ->
baixar; <= JEV_LIMIAR_NAO -> ignorar; no meio -> incerto). As outras duas Nouls
(`eh_procedimento`, `eh_outra_modalidade`) vão na MESMA chamada (são avaliadas em
paralelo, quase sem custo de tempo) e só são LOGADAS — servem para entender por
que o modelo errou, se errar.

Privacidade: só o texto do FRAME do laudo é enviado (nunca a tela do portal, que lista
outras pacientes), e `anonimizar` roda sempre antes do envio.

Robustez: laudo sem texto não é enviado; falha transitória (rede, 429, 5xx) é repetida;
depois de JEV_MAX_FALHAS falhas seguidas o JEV é desligado até o fim da execução, para
uma queda da API não somar minutos de espera por exame. Em todos esses casos quem
decide são as regras. O mesmo laudo em vários cards é perguntado uma vez só (cache).

Com JEV_DRY_RUN=1 não chama a API — só grava o texto anonimizado em
jev_amostras/ para conferir a anonimização antes do teste real.
"""
import os
import re
import json
import time
import hashlib
from datetime import datetime

import requests

from data_manager import remove_accents
from config import (
    JEV_API_URL, JEV_API_KEY, JEV_MODEL, JEV_TIMEOUT, JEV_MAX_CHARS,
    JEV_LIMIAR_SIM, JEV_LIMIAR_NAO, JEV_TENTATIVAS, JEV_MAX_FALHAS, CLASSIFICADOR_LAUDO,
    JEV_DRY_RUN, JEV_SALVAR_TEXTO, JEV_LOG_FILE, JEV_AMOSTRAS_DIR,
)

# ---------------------------------------------------------------------------
# Perguntas (espelham a Etapa B de deploy/FILTROS_RPA.md). true = sim.
# ---------------------------------------------------------------------------
PERGUNTA_DECISORA = "laudo_valido"

JEV_PERGUNTAS = {
    "laudo_valido": {
        "type": "noul",
        "instructions": (
            "Este documento é um LAUDO DIAGNÓSTICO de mamografia ou de ecografia "
            "(ultrassonografia) mamária ou axilar? Decida pelo TÍTULO do exame, no topo "
            "do documento, e não por palavras soltas no corpo."
        ),
        "criteria": {
            "true": (
                "O título do exame é mamografia (MG/MMG) ou ecografia/ultrassonografia "
                "mamária ou axilar, e o documento descreve o resultado desse exame. "
                "Continua sendo sim mesmo se o texto tiver a saudação 'Prezado(a) colega', "
                "mesmo se o corpo citar biópsia, RM ou outros exames (ex.: 'a biópsia não "
                "foi realizada', 'sugere-se RM'), e se ao menos uma das seções do "
                "documento for laudo válido de mamografia/ecografia."
            ),
            "false": (
                "O título do exame é um PROCEDIMENTO (biópsia, punção/PAAF, core biopsy, "
                "marcação ou localização pré-operatória, agulhamento, qualquer exame "
                "'guiado por' imagem), ou é outra modalidade (ressonância magnética RM/MR, "
                "tomografia TC/CT, PET, cintilografia, densitometria), ou é uma carta/"
                "encaminhamento que não é laudo diagnóstico."
            ),
        },
    },
    # Diagnósticas (só log): uma condição por pergunta, como a doc recomenda.
    "eh_procedimento": {
        "type": "noul",
        "instructions": (
            "O título do exame neste documento é um procedimento intervencionista "
            "(biópsia, punção/PAAF, core biopsy, marcação ou localização pré-operatória, "
            "agulhamento ou exame 'guiado por' imagem)?"
        ),
    },
    "eh_outra_modalidade": {
        "type": "noul",
        "instructions": (
            "O título do exame neste documento é de uma modalidade diferente de mamografia "
            "e ecografia (por exemplo ressonância magnética, tomografia, PET, cintilografia "
            "ou densitometria)?"
        ),
    },
}


# ---------------------------------------------------------------------------
# Anonimização
# ---------------------------------------------------------------------------
_PREPOSICOES = {"DE", "DA", "DO", "DAS", "DOS", "E"}
_ROTULOS_PESSOAIS = r"PACIENTE|NOME|PRONTUARIO|ATENDIMENTO|SOLICITANTE|MEDICO SOLICITANTE|CONVENIO|ASSINADO POR|ASSINADO DIGITALMENTE POR|RESPONSAVEL|DR\.?\s*\(A\)|DRA?\.?"
# Cabeçalho que se repete em cada página do PDF (cidade/data, paciente, médico, IDs e o
# aviso do site). No portal o laudo já vem SEM ele, começando no título: cortar deixa
# PDF e portal iguais para o modelo e tira de uma vez a parte com dados pessoais.
_CABECALHO_PDF = re.compile(r"^[ \t]*Porto Alegre,.{0,600}?Servico de Radiologia[ \t]*$\n?",
                            re.IGNORECASE | re.MULTILINE | re.DOTALL)
_MESES = r"JANEIRO|FEVEREIRO|MARCO|ABRIL|MAIO|JUNHO|JULHO|AGOSTO|SETEMBRO|OUTUBRO|NOVEMBRO|DEZEMBRO"


def anonimizar(texto: str, nome_paciente: str = "", cpf: str = "") -> str:
    """Remove nome/CPF da paciente, médicos, datas e identificadores numéricos.

    Trabalha sobre o texto SEM acento (o modelo entende português sem acento e
    isso deixa a troca do nome da paciente robusta a grafias com/sem acento)."""
    t = remove_accents(texto or "").replace("\ufeff", "")
    t = _CABECALHO_PDF.sub("", t)
    # O laudo às vezes traz "_" colado no nome ("Sra. FULANA SILVA_para localizacao").
    # "_" conta como letra para o \b das buscas abaixo, e o sobrenome passava inteiro.
    t = t.replace("_", " ")

    # 1) Nome da paciente (cada parte do nome, inteira, case-insensitive).
    partes = [p for p in remove_accents(nome_paciente or "").upper().split()
              if len(p) >= 3 and p not in _PREPOSICOES]
    for p in sorted(set(partes), key=len, reverse=True):
        t = re.sub(rf"\b{re.escape(p)}\b", "[PACIENTE]", t, flags=re.IGNORECASE)
    t = re.sub(r"\[PACIENTE\](?:\s+(?:de|da|do|das|dos|e)?\s*\[PACIENTE\])+", "[PACIENTE]", t,
               flags=re.IGNORECASE)

    # Qualquer nome depois de "Sr./Sra.", mesmo com grafia diferente da planilha.
    t = re.sub(r"\b([Ss]ra?\.?|SRA?\.?)[ \t]+(?:(?:\[PACIENTE\]|[A-Z][A-Za-z'\-]+|d[aeo]s?|e)(?![A-Za-z])[ \t]*)+",
               r"\1 [PACIENTE] ", t)

    # 2) Linhas com rótulo pessoal: mantém o rótulo, mascara o valor.
    t = re.sub(rf"(?im)^(\s*(?:{_ROTULOS_PESSOAIS})\s*[:\-])\s*.+$", r"\1 [MEDICO/DADO PESSOAL]", t)
    # "Dr(a). NOME" no meio da linha (ex.: "Prezado(a) colega Dr(a). FULANA"):
    # mascara do título até o fim da linha.
    t = re.sub(r"(?im)(\bDRA?\s*\.?\s*\(A\)\s*\.?|\bDRA?\.)(?!\s*\[)\s*:?.*$", r"\1 [MEDICO]", t)
    # CRM/CREMERS e afins
    t = re.sub(r"(?i)\b(CRM|CREMERS)\b[\s\-/:A-Z]*\d+[\s\-/A-Z]*", r"\1 [ID] ", t)

    # 3) CPF, datas e números longos (prontuário, acesso, protocolo...).
    t = re.sub(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b", "[CPF]", t)
    if cpf:
        digitos = re.sub(r"\D", "", cpf)
        if digitos:
            t = t.replace(digitos, "[CPF]")
    t = re.sub(r"\b\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}\b", "[DATA]", t)
    t = re.sub(rf"(?i)\b\d{{1,2}}\s+de\s+(?:{_MESES})\s+de\s+\d{{4}}\b", "[DATA]", t)
    t = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "[HORA]", t)
    t = re.sub(r"\b\d{5,}\b", "[ID]", t)
    t = re.sub(r"\S+@\S+\.\S+", "[EMAIL]", t)

    # Compacta espaços/linhas vazias e limita o tamanho.
    linhas = [" ".join(l.split()) for l in t.splitlines()]
    t = "\n".join(l for l in linhas if l)
    return t[:JEV_MAX_CHARS]


# ---------------------------------------------------------------------------
# Chamada à API (POST /v1/systemone)
# ---------------------------------------------------------------------------
_STATUS_TRANSITORIOS = {408, 425, 429, 500, 502, 503, 504, 529}
_cache = {}             # hash do texto anonimizado -> resultado (vale para a execução)
_falhas_seguidas = 0


class _FalhaTransitoria(RuntimeError):
    pass


def _chamar_api(texto_anon: str) -> dict:
    """Uma tentativa. Retorna o corpo da resposta já validado."""
    try:
        r = requests.post(
            JEV_API_URL,
            headers={"Authorization": f"Bearer {JEV_API_KEY}",
                     "Content-Type": "application/json"},
            json={"state": texto_anon, "model": JEV_MODEL, "questions": JEV_PERGUNTAS},
            timeout=JEV_TIMEOUT,
        )
    except (requests.ConnectionError, requests.Timeout) as e:
        raise _FalhaTransitoria(type(e).__name__) from e
    if r.status_code in _STATUS_TRANSITORIOS:
        raise _FalhaTransitoria(f"HTTP {r.status_code}")
    if r.status_code >= 400:  # chave inválida, pedido malformado: repetir não resolve
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    corpo = r.json()
    prob = ((corpo.get("answers") or {}).get(PERGUNTA_DECISORA) or {}).get("noul")
    if isinstance(prob, bool) or not isinstance(prob, (int, float)) or not 0 <= prob <= 1:
        raise ValueError(f"resposta sem '{PERGUNTA_DECISORA}' valido: {str(corpo)[:200]}")
    return corpo


def _chamar_com_retry(texto_anon: str) -> dict:
    for tentativa in range(1, JEV_TENTATIVAS + 1):
        try:
            return _chamar_api(texto_anon)
        except _FalhaTransitoria as e:
            if tentativa == JEV_TENTATIVAS:
                raise
            print(f"    [JEV] {e} (tentativa {tentativa}/{JEV_TENTATIVAS}), repetindo")
            time.sleep(2 ** (tentativa - 1))


def _decidir(prob: float) -> str:
    if prob >= JEV_LIMIAR_SIM:
        return "baixar"
    if prob <= JEV_LIMIAR_NAO:
        return "ignorar"
    return "incerto"


# ---------------------------------------------------------------------------
# Ponto de entrada usado pelo core.py
# ---------------------------------------------------------------------------
def descrever_modo() -> str:
    """Linha impressa no início da execução: quem está decidindo a Etapa B."""
    if CLASSIFICADOR_LAUDO == "regras":
        return "Classificador de laudo: REGRAS (JEV desligado)"
    quem = ("JEV decide, regras de reserva" if CLASSIFICADOR_LAUDO == "jev"
            else "REGRAS decidem, JEV só é registrado")
    aviso = ""
    if JEV_DRY_RUN:
        aviso = " | AVISO: JEV_DRY_RUN=1, a API não será chamada (decidem as regras)"
    elif not JEV_API_KEY:
        aviso = " | AVISO: TYPESAFE_API_KEY vazia, o JEV não será chamado (decidem as regras)"
    return (f"Classificador de laudo: {CLASSIFICADOR_LAUDO.upper()} ({quem}) | {JEV_MODEL} | "
            f"limiares {JEV_LIMIAR_NAO}/{JEV_LIMIAR_SIM}{aviso}")


def _hash8(s: str) -> str:
    return hashlib.sha1((s or "").encode("utf-8", "ignore")).hexdigest()[:8]


def _registrar(evento: dict):
    try:
        os.makedirs(os.path.dirname(JEV_LOG_FILE), exist_ok=True)
        with open(JEV_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(evento, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"    [JEV] falha ao gravar log: {type(e).__name__}")


def _salvar_amostra(h: str, texto_anon: str, nome_exame: str, regras: str):
    try:
        os.makedirs(JEV_AMOSTRAS_DIR, exist_ok=True)
        with open(os.path.join(JEV_AMOSTRAS_DIR, f"laudo_{h}.txt"), "w", encoding="utf-8") as f:
            f.write(f"# exame (card): {remove_accents(nome_exame)}\n"
                    f"# decisao_regras: {regras}\n\n{texto_anon}\n")
    except Exception as e:
        print(f"    [JEV] falha ao gravar amostra: {type(e).__name__}")


def _perguntar(texto_anon: str) -> dict:
    """Pergunta ao JEV e devolve os campos do resultado. Nunca levanta exceção."""
    global _falhas_seguidas
    if not re.search(r"\w", texto_anon):
        return {"erro": "laudo_sem_texto"}
    if JEV_DRY_RUN:
        return {"erro": "dry_run"}
    if not JEV_API_KEY:
        return {"erro": "TYPESAFE_API_KEY vazio"}
    if _falhas_seguidas >= JEV_MAX_FALHAS:
        return {"erro": "jev_desligado_por_falhas"}
    try:
        corpo = _chamar_com_retry(texto_anon)
    except Exception as e:
        _falhas_seguidas += 1
        if _falhas_seguidas == JEV_MAX_FALHAS:
            print(f"    [JEV] AVISO: {JEV_MAX_FALHAS} falhas seguidas — JEV desligado até o "
                  f"fim da execução; decidem as regras")
        return {"erro": f"{type(e).__name__.lstrip('_')}: {str(e)[:250]}"}
    _falhas_seguidas = 0

    probs = {k: round(float(v["noul"]), 4) for k, v in corpo["answers"].items()
             if isinstance(v, dict) and isinstance(v.get("noul"), (int, float))}
    prob = probs[PERGUNTA_DECISORA]
    decisao = _decidir(prob)
    uso = corpo.get("usage") or {}
    return {
        "ok": decisao != "incerto",
        "decisao": decisao,
        "prob": prob,
        "probs": probs,
        "motivo": " ".join(f"{k}={v:.2f}" for k, v in probs.items()),
        "erro": "incerto" if decisao == "incerto" else "",
        "modelo": corpo.get("model", ""),
        "tokens_entrada": uso.get("input_tokens") or 0,
        "tokens_saida": uso.get("output_tokens") or 0,
    }


def classificar_laudo(texto_laudo: str, *, nome_paciente: str, cpf: str,
                      nome_exame: str, decisao_regras: str, motivo_regras: str) -> dict:
    """Classifica UM laudo. Nunca levanta exceção.

    ok=False quando não há decisão utilizável (laudo vazio, dry-run, erro da API ou
    probabilidade na faixa incerta) — o chamador usa as regras nesse caso."""
    try:
        texto_anon, erro_anon = anonimizar(texto_laudo, nome_paciente, cpf), ""
    except Exception as e:  # sem anonimizar, nada sai daqui: as regras decidem
        texto_anon, erro_anon = "", f"falha_anonimizacao: {type(e).__name__}"
    h = _hash8(texto_anon)
    if JEV_SALVAR_TEXTO or JEV_DRY_RUN:
        _salvar_amostra(h, texto_anon, nome_exame, f"{decisao_regras} {motivo_regras}".strip())

    res = {"ok": False, "decisao": None, "prob": None, "probs": {}, "motivo": "", "erro": "",
           "modelo": "", "tokens_entrada": 0, "tokens_saida": 0}
    t0 = time.time()
    do_cache = h in _cache
    if do_cache:
        res.update(_cache[h], tokens_entrada=0, tokens_saida=0)
    else:
        res.update({"erro": erro_anon} if erro_anon else _perguntar(texto_anon))
        if res["prob"] is not None:  # só guarda resposta real, nunca erro
            _cache[h] = dict(res)
    res.update(cache=do_cache, latencia_s=round(time.time() - t0, 2), laudo_hash=h,
               decisao_regras=decisao_regras, motivo_regras=motivo_regras,
               concorda=(res["decisao"] == decisao_regras) if res["ok"] else None)

    _registrar({
        "quando": datetime.now().isoformat(timespec="seconds"),
        "modo": CLASSIFICADOR_LAUDO,
        "nome_exame": remove_accents(nome_exame),
        "limiares": [JEV_LIMIAR_NAO, JEV_LIMIAR_SIM],
        "chars_enviados": len(texto_anon),
        **{k: v for k, v in res.items() if k not in ("ok", "motivo")},
    })
    status = res["decisao"] or "sem decisao"
    detalhe = res["motivo"] or res["erro"]
    print(f"    [JEV] {nome_exame}: jev={status} ({detalhe}) | regras={decisao_regras} "
          f"| {'cache' if do_cache else str(res['latencia_s']) + 's'} | laudo={h}")
    return res
