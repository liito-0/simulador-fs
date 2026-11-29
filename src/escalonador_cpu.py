"""Escalonador de CPU da Etapa 5: prioridades + Round-Robin, syscalls, mutex e métricas.

Todo o tempo é simulado em milissegundos inteiros: a CPU executa 1ms por vez.
O módulo integra as peças já existentes:

- ``Processo`` (ciclo de vida e burst);
- ``GerenciadorEventos`` (bloqueio e desbloqueio por syscall);
- ``Mutex``/``ThreadSimulada`` (exclusão mútua);
- ``MemoriaVirtual`` (cada ms de CPU referencia uma página).
"""
import heapq
import itertools
import random
import re
from collections import deque
from dataclasses import dataclass
from typing import Optional

from mutex import Mutex, ThreadSimulada
from processo import ProcessoError
from syscall import GerenciadorEventos, Syscall, SyscallError

ALEATORIA = "random"
ALGORITMOS = {
    "priority_rr": "Priority_RR (Prioridade + Round-Robin)",
    "rr": "RR (Round-Robin sem prioridades)",
}
LIMITE_SIMULACAO_MS = 1_000_000
NOMES_POLITICA_CURTOS = {"lru": "LRU", "fifo": "FIFO", "second_chance": "Segunda Chance"}


class CPUError(ProcessoError):
    pass


# ---------------------------------------------------------------- parsing
_RE_TEMPO = re.compile(r"\s*(\d+)\s*(?:ms)?\s*", re.I)
_RE_SYS_NATURAL = re.compile(
    r"(\S+)\s+at\s+(\d+)\s*(?:ms)?\s*\(\s*duration\s*:\s*(\d+)\s*(?:ms)?\s*\)", re.I)
_RE_SYS_LEGADO = re.compile(r"([^:\s]+):(\d+)\s*(?:ms)?:(\d+)\s*(?:ms)?", re.I)
_RE_THREAD = re.compile(
    r"(\S+)\s+lock\s+(\S+)\s+at\s+(\d+)\s*(?:ms)?\s+hold\s+(\d+)\s*(?:ms)?", re.I)


def parse_tempo(texto, campo="tempo"):
    """Aceita ``8`` ou ``8ms`` e devolve o inteiro em milissegundos."""
    m = _RE_TEMPO.fullmatch(str(texto))
    if not m:
        raise CPUError(f"Valor inválido para {campo}: '{texto}' (use inteiro ou Nms, ex.: 8ms).")
    return int(m.group(1))


def parse_syscall(texto):
    """Interpreta uma syscall: ``read_disk at 3ms (duration: 4ms)``,
    ``read_disk:3:4`` (formato legado) ou ``random``."""
    t = str(texto).strip()
    if t.lower() == ALEATORIA:
        return ALEATORIA
    m = _RE_SYS_NATURAL.fullmatch(t) or _RE_SYS_LEGADO.fullmatch(t)
    if not m:
        raise SyscallError(
            "Syscall inválida: use \"tipo at 3ms (duration: 4ms)\", tipo:instante:duracao "
            "(ex.: read_disk:3:4) ou random."
        )
    syscall = Syscall(m.group(1), int(m.group(2)), int(m.group(3)))
    syscall.validar()
    return syscall


def parse_syscalls(valores):
    """Devolve ``(lista_de_Syscall, aleatoria)`` para vários ``--syscall``."""
    syscalls, aleatoria = [], False
    for valor in valores:
        item = parse_syscall(valor)
        if item == ALEATORIA:
            aleatoria = True
        else:
            syscalls.append(item)
    return syscalls, aleatoria


def parse_threads(valores):
    """Interpreta ``"T1 lock Buffer_Video at 4ms hold 3ms"`` -> (tid, mutex, at, hold)."""
    planos, usados = [], set()
    for valor in valores:
        m = _RE_THREAD.fullmatch(str(valor).strip())
        if not m:
            raise CPUError(
                "Thread inválida: use \"T1 lock Buffer_Video at 4ms hold 3ms\"."
            )
        tid, mutex, inicio, hold = m.group(1), m.group(2), int(m.group(3)), int(m.group(4))
        if hold <= 0:
            raise CPUError("O tempo de posse do mutex (hold) deve ser positivo.")
        if tid in usados:
            raise CPUError(f"Thread '{tid}' informada mais de uma vez.")
        usados.add(tid)
        planos.append((tid, mutex, inicio, hold))
    return planos


def rotulo_prioridade(prioridade):
    return "Alta" if prioridade <= 1 else "Baixa"


def tabela(cabecalhos, linhas):
    """Tabela ASCII com larguras automáticas."""
    linhas = [[str(c) for c in linha] for linha in linhas]
    larguras = [max(len(str(c)) for c in coluna) for coluna in zip(cabecalhos, *linhas)]
    sep = "+" + "+".join("-" * (w + 2) for w in larguras) + "+"

    def fmt(celulas):
        return "| " + " | ".join(str(c).center(w) for c, w in zip(celulas, larguras)) + " |"

    return [sep, fmt(cabecalhos), sep] + [fmt(linha) for linha in linhas] + [sep]


# ------------------------------------------------------------ estruturas
@dataclass
class Estat:
    pid: int
    nome: str
    prioridade: int
    burst: int
    chegada: int
    espera: int = 0
    bloqueio: int = 0
    inicio: Optional[int] = None
    fim: Optional[int] = None

    @property
    def tat(self):
        return None if self.fim is None else self.fim - self.chegada

    @property
    def resposta(self):
        return None if self.inicio is None else self.inicio - self.chegada


@dataclass(eq=False)
class PlanoThread:
    thread: ThreadSimulada
    mutex: str
    instante: int      # tempo de CPU do processo em que a thread tenta o lock
    hold: int          # ms (globais) que a thread mantém o mutex
    estado: str = "PENDENTE"


# ------------------------------------------------------------ simulador
class SimuladorCPU:
    def __init__(self, memoria, seed=None):
        self.mem = memoria
        self.rng = random.Random(seed)
        self.t = 0
        self.eventos = GerenciadorEventos()
        self.algoritmo = "priority_rr"
        self.filas = {}
        self.conhecidos = {}
        self.stats = {}
        self.chegando = []
        self.trocas = 0
        self.ultimo_pid = None
        self.ocupado = 0
        self.ocioso = 0
        self.log = []
        self.estado_moldura = {}
        self.mutexes = {}
        self.planos = []
        self.plano_de = {}
        self.agenda_mutex = []
        self._seq = itertools.count()

    # ---------------------------------------------------------- registro
    def sincronizar(self):
        """Alinha o simulador com os processos existentes na memória."""
        atuais = {p.pid: p for p in self.mem.processos.values()}
        for pid in [pid for pid in self.conhecidos if pid not in atuais]:
            self._esquecer(pid)
        for pid, proc in atuais.items():
            if pid not in self.conhecidos:
                self._registrar(proc)

    def _registrar(self, proc):
        proc.aceitar()
        chegada = max(proc.tempo_chegada, self.t)
        self.conhecidos[proc.pid] = proc
        self.stats[proc.pid] = Estat(proc.pid, proc.nome, proc.prioridade, proc.burst, chegada)
        if proc.io_aleatorio and not proc.syscalls:
            self._sortear_io(proc)
        self._gerar_referencias(proc)
        if proc.estado == "CONCLUIDO":
            self.stats[proc.pid].fim = self.t
        elif chegada <= self.t:
            self._enfileirar(proc)
        else:
            self.chegando.append(proc)

    def _esquecer(self, pid):
        proc = self.conhecidos.pop(pid)
        estat = self.stats.get(pid)
        if estat is not None and estat.fim is None:
            del self.stats[pid]
        self._remover_das_filas(proc)
        self.chegando = [p for p in self.chegando if p is not proc]
        self._limpar_threads(proc)

    def _sortear_io(self, proc):
        if proc.burst < 2:
            self.log.append(
                f"[SYSCALL ALEATÓRIA] PID {proc.pid}: burst de {proc.burst}ms é curto "
                "demais para sortear um I/O."
            )
            return
        disparo = self.rng.randint(1, proc.burst - 1)
        duracao = self.rng.randint(1, 4)
        proc.syscalls.append(Syscall("io_aleatorio", disparo, duracao))
        self.log.append(
            f"[SYSCALL ALEATÓRIA] PID {proc.pid} ({proc.nome}): evento de I/O sorteado para "
            f"t_cpu={disparo}ms (duração: {duracao}ms)."
        )

    def _gerar_referencias(self, proc):
        """Sem --page, gera referências dinâmicas (com localidade) às páginas do processo."""
        virtual = self.mem.virtual
        if (proc.tipo != "normal" or virtual is None or proc.referencias_paginas
                or proc.pid not in virtual.tabelas):
            return
        paginas = len(virtual.tabelas[proc.pid])
        refs = []
        for _ in range(proc.burst):
            if refs and self.rng.random() < 0.6:
                refs.append(self.rng.choice(refs[-3:]))
            else:
                refs.append(self.rng.randrange(paginas))
        proc.referencias_paginas = refs

    # ------------------------------------------------------------- filas
    def _nivel(self, proc):
        return proc.prioridade if self.algoritmo == "priority_rr" else 0

    def _remover_das_filas(self, proc):
        for nivel, dq in self.filas.items():
            self.filas[nivel] = deque(p for p in dq if p is not proc)

    def _enfileirar(self, proc, frente=False):
        self._remover_das_filas(proc)
        dq = self.filas.setdefault(self._nivel(proc), deque())
        dq.appendleft(proc) if frente else dq.append(proc)

    def _primeiro_nivel(self):
        for nivel in sorted(self.filas):
            dq = self.filas[nivel]
            while dq and (dq[0].estado != "PRONTO" or dq[0].pid not in self.conhecidos):
                dq.popleft()
            if dq:
                return nivel
        return None

    def _espiar(self):
        nivel = self._primeiro_nivel()
        return None if nivel is None else self.filas[nivel][0]

    def _proximo(self):
        nivel = self._primeiro_nivel()
        return None if nivel is None else self.filas[nivel].popleft()

    def _ha_prioridade_maior(self, nivel):
        primeiro = self._primeiro_nivel()
        return primeiro is not None and primeiro < nivel

    def _reconstruir_filas(self):
        ordem = [p for nivel in sorted(self.filas) for p in self.filas[nivel]]
        if self.algoritmo == "rr":   # fila única: ordem de chegada
            ordem.sort(key=lambda p: (self.stats[p.pid].chegada, p.pid))
        self.filas = {}
        for proc in ordem:
            if proc.estado == "PRONTO":
                self._enfileirar(proc)

    def definir_algoritmo(self, algoritmo):
        chave = str(algoritmo).lower().replace("-", "_")
        if chave not in ALGORITMOS:
            raise CPUError(
                "Algoritmo inválido: use Priority_RR ou RR."
            )
        if chave != self.algoritmo:
            self.algoritmo = chave
            self._reconstruir_filas()

    # ---------------------------------------------------- núcleo de tempo
    def _drenar_log(self):
        linhas, self.log = self.log, []
        return linhas

    def _despachar(self, proc):
        self._remover_das_filas(proc)
        estat = self.stats[proc.pid]
        if estat.inicio is None:
            estat.inicio = self.t
        if self.ultimo_pid is not None and self.ultimo_pid != proc.pid:
            self.trocas += 1
        self.ultimo_pid = proc.pid
        proc.transicionar_para("EXECUTANDO")

    def _executar_ms(self, proc):
        """Executa 1ms de CPU. Devolve (ms_consumidos, evento_de_pagina | None)."""
        virtual = self.mem.virtual if proc.tipo == "normal" else None
        cpu_antes = proc.tempo_cpu
        acessos_antes = virtual.acessos if virtual is not None else 0
        if virtual is not None:
            virtual.relogio_externo = self.t + 1
        try:
            proc.avancar_cpu(1, virtual, self.eventos, instante_global=self.t)
        except Exception:
            if proc.estado == "EXECUTANDO":
                proc.transicionar_para("PRONTO")
                self._enfileirar(proc, frente=True)
            raise
        finally:
            if virtual is not None:
                virtual.relogio_externo = None
        consumiu = proc.tempo_cpu - cpu_antes
        acesso = None
        if virtual is not None and virtual.acessos > acessos_antes:
            acesso = dict(virtual.ultimo_evento)
            self.estado_moldura[acesso["frame"]] = "HIT" if acesso["hit"] else "PAGE FAULT (NEW)"
        if consumiu:
            self._avancar_relogio(proc)
            self._verificar_planos(proc)
        return consumiu, acesso

    def _avancar_relogio(self, executando=None):
        """Passa 1ms: contabiliza espera/bloqueio e processa chegadas e eventos."""
        for pid, proc in self.conhecidos.items():
            estat = self.stats[pid]
            if proc is executando:
                continue
            if proc.estado == "PRONTO" and estat.chegada <= self.t:
                estat.espera += 1
            elif proc.estado == "BLOQUEADO":
                estat.bloqueio += 1
        self.t += 1
        if executando is not None:
            self.ocupado += 1
        else:
            self.ocioso += 1
        self._processar_tempo()

    def _processar_tempo(self):
        for proc in [p for p in self.chegando if self.stats[p.pid].chegada <= self.t]:
            self.chegando.remove(proc)
            self._enfileirar(proc)
            self.log.append(f"[{self.t}ms]       Chegada: PID {proc.pid} ({proc.nome}) entra na Fila de Pronto.")
        for proc in self.eventos.processar_eventos(self.t):
            if proc.pid not in self.conhecidos:
                continue
            tipo = proc.syscalls_executadas[-1].tipo if proc.syscalls_executadas else "E/S"
            self.log.append(
                f"[{self.t}ms]       Evento E/S: PID {proc.pid} ({proc.nome}) encerra "
                f"{tipo} -> Estado BLOQUEADO -> PRONTO"
            )
            if proc.burst_restante == 0:
                proc.transicionar_para("CONCLUIDO")
                self.stats[proc.pid].fim = self.t
                self.log.append(f"[{self.t}ms]       PID {proc.pid} ({proc.nome}) CONCLUÍDO!")
            else:
                self._enfileirar(proc)
        while self.agenda_mutex and self.agenda_mutex[0][0] <= self.t:
            _, _, thread, nome = heapq.heappop(self.agenda_mutex)
            mutex = self.mutexes.get(nome)
            if mutex is not None and mutex.proprietario is thread:
                self._liberar(thread, mutex)

    # -------------------------------------------------- threads e mutex
    @staticmethod
    def _nome_thread(thread):
        pid = thread.processo.pid if thread.processo is not None else "?"
        return f"{thread.tid} (PID {pid})"

    def _mutex(self, nome):
        if nome not in self.mutexes:
            self.mutexes[nome] = Mutex(nome)
        return self.mutexes[nome]

    def criar_thread(self, proc, tid):
        if any(t.tid == tid for t in proc.threads):
            raise CPUError(f"O processo '{proc.nome}' já possui a thread '{tid}'.")
        thread = ThreadSimulada(tid, proc)
        proc.threads.append(thread)
        return thread

    def registrar_planos(self, proc, planos):
        for tid, nome_mutex, instante, hold in planos:
            thread = self.criar_thread(proc, tid)
            plano = PlanoThread(thread, nome_mutex, instante, hold)
            self.planos.append(plano)
            self.plano_de[id(thread)] = plano

    def _achar_thread(self, proc, tid):
        for thread in proc.threads:
            if thread.tid == tid:
                return thread
        raise CPUError(f"Thread '{tid}' não existe no processo '{proc.nome}'.")

    def _verificar_planos(self, proc):
        for plano in self.planos:
            if (plano.estado == "PENDENTE" and plano.thread.processo is proc
                    and proc.tempo_cpu >= plano.instante):
                plano.estado = "ATIVO"
                self._tentar_lock(plano.thread, plano.mutex)

    def _agendar_hold(self, thread):
        plano = self.plano_de.get(id(thread))
        if plano is not None:
            heapq.heappush(self.agenda_mutex,
                           (self.t + plano.hold, next(self._seq), thread, plano.mutex))

    def _tentar_lock(self, thread, nome):
        mutex = self._mutex(nome)
        anterior = thread.estado
        self.log.append(
            f"[t={self.t}ms] Thread {self._nome_thread(thread)} tenta acessar "
            f"Região Crítica ('{nome}')."
        )
        thread.estado = "EXECUTANDO"
        try:
            adquiriu = mutex.adquirir(thread)
        except Exception:
            thread.estado = anterior
            raise
        if adquiriu:
            self.log.append(
                f"        Mutex [LIVRE] -> {thread.tid} adquire o Mutex [BLOQUEADO]."
            )
            self._agendar_hold(thread)
        else:
            dono = mutex.proprietario
            self.log.append(f"        Mutex [BLOQUEADO por {self._nome_thread(dono)}]!")
            self.log.append(
                f"        - Mudança de Estado de {thread.tid}: EXECUTANDO -> BLOQUEADO "
                "(Aguardando Mutex)."
            )
        return adquiriu

    def _liberar(self, thread, mutex):
        proxima = mutex.liberar(thread)
        thread.estado = "CONCLUIDO" if id(thread) in self.plano_de else "PRONTO"
        self.log.append(
            f"[t={self.t}ms] Thread {self._nome_thread(thread)} libera o Mutex "
            f"'{mutex.nome}' [LIVRE]."
        )
        if proxima is not None:
            proxima.estado = "EXECUTANDO"
            self.log.append(
                f"        - {self._nome_thread(proxima)}: BLOQUEADO -> EXECUTANDO "
                f"(recebe o Mutex '{mutex.nome}')."
            )
            self._agendar_hold(proxima)

    def _limpar_threads(self, proc):
        for thread in proc.threads:
            for mutex in self.mutexes.values():
                if mutex.proprietario is thread:
                    self._liberar(thread, mutex)
                if any(t is thread for t in mutex.fila):
                    mutex.fila = [t for t in mutex.fila if t is not thread]
                    thread.mutex_aguardado = None
        self.planos = [pl for pl in self.planos if pl.thread.processo is not proc]

    def lock(self, proc, tid, nome_mutex):
        self.sincronizar()
        thread = self._achar_thread(proc, tid)
        self._tentar_lock(thread, nome_mutex)
        return self._drenar_log()

    def unlock(self, proc, tid, nome_mutex):
        self.sincronizar()
        thread = self._achar_thread(proc, tid)
        mutex = self.mutexes.get(nome_mutex)
        if mutex is None:
            raise CPUError(f"Mutex '{nome_mutex}' não existe.")
        self._liberar(thread, mutex)
        return self._drenar_log()

    def status_mutex(self):
        linhas = ["--- MUTEXES E THREADS ---"]
        if not self.mutexes:
            linhas.append("Nenhum mutex em uso.")
        for nome, mutex in sorted(self.mutexes.items()):
            if mutex.livre:
                linhas.append(f"Mutex '{nome}': LIVRE")
            else:
                espera = ", ".join(self._nome_thread(t) for t in mutex.fila) or "(ninguém)"
                linhas.append(
                    f"Mutex '{nome}': OCUPADO por {self._nome_thread(mutex.proprietario)} "
                    f"| Fila de espera: {espera}"
                )
        threads = [t for p in self.mem.processos.values() for t in p.threads]
        if threads:
            linhas.append("")
            for t in threads:
                aguarda = f" (aguardando '{t.mutex_aguardado.nome}')" if t.mutex_aguardado else ""
                linhas.append(f"Thread {self._nome_thread(t)}: {t.estado}{aguarda}")
        return linhas

    # -------------------------------------------------- run_simulation
    def _formatar_acesso(self, ev):
        pol = NOMES_POLITICA_CURTOS.get(ev["politica"], ev["politica"])
        pagina = ev["pagina"]
        if ev["hit"]:
            historico = "Histórico LRU" if ev["politica"] == "lru" else "Último acesso"
            return [
                f"CPU acessa: Página Lógica {pagina:02d} -> [RAM: Moldura {ev['frame']:02d} - HIT] "
                f"| {historico}: Pág {pagina:02d} atualizada (t={ev['tempo']}ms)"
            ]
        linhas = [f"CPU acessa: Página Lógica {pagina:02d} -> [PAGE FAULT!]"]
        vitima = ev["vitima"]
        if vitima is None:
            linhas.append("Moldura livre na RAM: sem necessidade de substituição.")
        else:
            nome = self.conhecidos[vitima["pid"]].nome if vitima["pid"] in self.conhecidos else "?"
            motivo = (f"não usada há {vitima['idade']}ms" if ev["politica"] == "lru"
                      else f"escolhida pela política {pol}")
            destino = ("removida para o Swap" if vitima["destino"] == "swap"
                       else "removida (página limpa, descartada sem gravar no Swap)")
            linhas.append(
                f"Substituição {pol}: Página Lógica {vitima['pagina']} do PID {vitima['pid']} "
                f"({nome}) ({motivo}) {destino}."
            )
        linhas.append(f"Página Lógica {pagina} alocada na Moldura {ev['frame']:02d}.")
        return linhas

    def _linhas_bloqueio(self, proc):
        syscall = proc.syscalls_executadas[-1]
        desbloqueio = None
        for evento in self.eventos.eventos_pendentes():
            if evento["processo"] is proc:
                desbloqueio = evento["instante"]
        proximo = self._espiar()
        selecionado = (f"PID {proximo.pid} ({proximo.nome})" if proximo
                       else "nenhum (CPU ociosa até um evento)")
        return [
            f"[SYSCALL DETECTADA]: PID {proc.pid} atingiu a instrução '{syscall.tipo}' "
            f"agendada para t={syscall.instante_disparo}ms de CPU!",
            "- Mudança de Estado: EXECUTANDO -> BLOQUEADO (E/S: "
            f"{syscall.tipo}).",
            f"- Tempo de Retorno Previsto do Bloqueio: {syscall.duracao_bloqueio}ms "
            f"(Desbloqueio em t={desbloqueio}ms).",
            f"- CPU liberada -> Escalonador seleciona próximo processo da Fila de Pronto: "
            f"{selecionado}.",
        ]

    def _resumo_memoria(self, hits, faults):
        virtual = self.mem.virtual
        linhas = ["", "[RESUMO DA GERÊNCIA DE MEMÓRIA (RAM DINÂMICA)]"]
        if virtual is None:
            return linhas + ["Memória virtual indisponível."]
        ocupadas = []
        for frame, ocupante in enumerate(virtual.molduras):
            if ocupante is None:
                continue
            pid, pagina = ocupante
            entrada = virtual.tabelas[pid][pagina]
            ocupadas.append((entrada.ultimo_acesso, frame, pid, pagina))
        if not ocupadas:
            linhas.append("Nenhuma moldura ocupada.")
        else:
            ocupadas.sort()
            limite = 16
            linhas_tabela = [
                (f"Moldura {frame:02d}", f"PID {pid} / P{pagina}",
                 self.estado_moldura.get(frame, "RESIDENTE"), f"t = {acesso} ms")
                for acesso, frame, pid, pagina in ocupadas[-limite:]
            ]
            rotulo = "Último Acesso (LRU)" if virtual.politica == "lru" else "Último Acesso"
            linhas.extend(tabela(["Moldura RAM (F)", "Processo/Pág", "Estado de Acesso", rotulo],
                                 linhas_tabela))
            if len(ocupadas) > limite:
                linhas.append(f"... e mais {len(ocupadas) - limite} moldura(s) mais antigas.")
        linhas.append(
            f"Molduras ocupadas/livres: {virtual.molduras_usadas}/{virtual.molduras_livres} | "
            f"Nesta execução: {hits} HIT(s), {faults} PAGE FAULT(s)"
        )
        return linhas

    def run_simulation(self, proc, passos):
        self.sincronizar()
        if passos <= 0:
            raise CPUError("O número de passos deve ser positivo.")
        if proc.pid not in self.conhecidos:
            raise CPUError(f"Processo '{proc.nome}' não está na simulação.")
        estat = self.stats[proc.pid]
        if proc.estado == "CONCLUIDO":
            raise CPUError(f"Processo '{proc.nome}' já está CONCLUÍDO.")
        if proc.estado == "BLOQUEADO":
            desbloqueio = proc.informacoes_bloqueio.get("instante_desbloqueio")
            raise CPUError(
                f"Processo '{proc.nome}' está BLOQUEADO (E/S) até t={desbloqueio}ms "
                f"(agora t={self.t}ms)."
            )
        if estat.chegada > self.t:
            raise CPUError(
                f"Processo '{proc.nome}' chega somente em t={estat.chegada}ms (agora t={self.t}ms)."
            )
        saida = self._drenar_log()
        self._despachar(proc)
        hits = faults = 0
        for passo in range(1, passos + 1):
            consumiu, acesso = self._executar_ms(proc)
            if consumiu:
                saida.append("")
                saida.append(f"--- STEP {passo} (t={self.t}ms) | Executando PID {proc.pid} "
                             f"({proc.nome}) ---")
            if acesso is not None:
                hits += acesso["hit"]
                faults += not acesso["hit"]
                saida.extend(self._formatar_acesso(acesso))
            saida.extend(self._drenar_log())
            if proc.estado == "BLOQUEADO":
                saida.append("")
                saida.extend(self._linhas_bloqueio(proc))
                break
            if proc.estado == "CONCLUIDO":
                estat.fim = self.t
                saida.append(f"[PROCESSO CONCLUÍDO] PID {proc.pid} ({proc.nome}) terminou em "
                             f"t={self.t}ms.")
                break
        if proc.estado == "EXECUTANDO":
            proc.transicionar_para("PRONTO")
            self._enfileirar(proc, frente=True)
        saida.extend(self._drenar_log())
        saida.extend(self._resumo_memoria(hits, faults))
        return saida

    # ---------------------------------------------------------- schedule
    def _linha_fila(self, proc):
        return f"PID {proc.pid} (Burst {proc.burst_restante}ms)"

    def _fila_inicial(self):
        linhas = ["Fila de Pronto Inicial:"]
        ativos = [p for p in self.conhecidos.values() if p.estado == "PRONTO"
                  and self.stats[p.pid].chegada <= self.t]
        if not ativos:
            linhas.append("- (vazia)")
        niveis = {}
        for nivel in sorted(self.filas):
            for proc in self.filas[nivel]:
                if proc.estado == "PRONTO":
                    niveis.setdefault(nivel, []).append(proc)
        for nivel, procs in sorted(niveis.items()):
            itens = ", ".join(self._linha_fila(p) for p in procs)
            if self.algoritmo == "priority_rr":
                prioridade = procs[0].prioridade
                nome = f"Prioridade {prioridade} ({rotulo_prioridade(prioridade)})"
                linhas.append(f"- {nome}: [{itens}]")
            else:
                linhas.append(f"- Fila única (Round-Robin): [{itens}]")
        for proc in self.chegando:
            linhas.append(f"- Chega em t={self.stats[proc.pid].chegada}ms: "
                          f"{self._linha_fila(proc)} (Prioridade {proc.prioridade})")
        for proc in self.conhecidos.values():
            if proc.estado == "BLOQUEADO":
                desbloqueio = proc.informacoes_bloqueio.get("instante_desbloqueio")
                linhas.append(f"- Bloqueado até t={desbloqueio}ms: {self._linha_fila(proc)}")
        return linhas

    def escalonar(self, quantum, algoritmo="priority_rr"):
        self.sincronizar()
        if not isinstance(quantum, int) or quantum <= 0:
            raise CPUError("O quantum deve ser um inteiro positivo (ex.: 2ms).")
        self.definir_algoritmo(algoritmo)
        if all(p.estado == "CONCLUIDO" for p in self.conhecidos.values()):
            raise CPUError("Não há processos pendentes para escalonar.")
        saida = self._drenar_log()
        saida.append(f"[ESCALONADOR] Algoritmo: {ALGORITMOS[self.algoritmo]} | "
                     f"Quantum: {quantum}ms")
        saida.extend(self._fila_inicial())
        saida.extend(["", "--- LINHA DO TEMPO DA CPU ---"])
        limite = self.t + LIMITE_SIMULACAO_MS
        while any(p.estado != "CONCLUIDO" for p in self.conhecidos.values()):
            if self.t > limite:
                raise CPUError("Simulação interrompida: limite de tempo excedido.")
            proc = self._proximo()
            if proc is None:
                inicio = self.t
                while self._espiar() is None:
                    esperando = self.chegando or any(
                        p.estado == "BLOQUEADO" for p in self.conhecidos.values())
                    if not esperando:
                        raise CPUError("Estado inconsistente: nenhum processo executável.")
                    self._avancar_relogio()
                saida.append(f"[{inicio}ms - {self.t}ms] CPU ociosa "
                             "(aguardando E/S ou chegada de processo)")
                saida.extend(self._drenar_log())
                continue
            saida.extend(self._rodar_fatia(proc, quantum))
        saida.extend(["", *self.relatorio_metricas()])
        return saida

    def _rodar_fatia(self, proc, quantum):
        inicio = self.t
        nivel = self._nivel(proc)
        fila = f"P{nivel}" if self.algoritmo == "priority_rr" else "de Pronto (RR)"
        self._despachar(proc)
        usado = 0
        paginas = []
        while True:
            consumiu, acesso = self._executar_ms(proc)
            usado += consumiu
            if acesso is not None:
                paginas.append(f"P{acesso['pagina']} {'HIT' if acesso['hit'] else 'FAULT'}")
            if proc.estado == "CONCLUIDO":
                self.stats[proc.pid].fim = self.t
                motivo = f"PID {proc.pid} CONCLUÍDO!"
                break
            if proc.estado == "BLOQUEADO":
                syscall = proc.syscalls_executadas[-1]
                desbloqueio = proc.informacoes_bloqueio["instante_desbloqueio"]
                motivo = (f"Dispara Syscall {syscall.tipo} -> Estado BLOQUEADO "
                          f"(até t={desbloqueio}ms)")
                break
            if self._ha_prioridade_maior(nivel):
                maior = self._espiar()
                proc.transicionar_para("PRONTO")
                self._enfileirar(proc, frente=True)
                motivo = (f"Preemptado por prioridade maior (PID {maior.pid}) -> "
                          f"Volta ao início da Fila {fila}")
                break
            if usado >= quantum:
                proc.transicionar_para("PRONTO")
                self._enfileirar(proc)
                motivo = f"Quantum {quantum}ms expirou -> Volta p/ Fila {fila}"
                break
        linhas = [f"[{inicio}ms - {self.t}ms] Executando PID {proc.pid} ({proc.nome}) | {motivo}"]
        if paginas:
            linhas.append("        Páginas referenciadas: " + ", ".join(paginas))
        linhas.extend(self._drenar_log())
        return linhas

    # ----------------------------------------------------------- métricas
    def relatorio_metricas(self):
        self.sincronizar()
        estats = sorted(self.stats.values(), key=lambda e: e.pid)
        if not estats:
            return ["Nenhum processo na simulação."]
        virtual = self.mem.virtual
        linhas_tabela = []
        for e in estats:
            faults = virtual.faults_por_pid.get(e.pid, 0) if virtual is not None else 0
            linhas_tabela.append((
                f"PID {e.pid}", e.nome, e.prioridade, f"{e.chegada} ms", f"{e.burst} ms",
                f"{e.bloqueio} ms", "-" if e.fim is None else f"{e.fim} ms",
                f"{e.espera} ms", "-" if e.tat is None else f"{e.tat} ms",
                "-" if e.resposta is None else f"{e.resposta} ms", faults,
            ))
        linhas = ["================ METRICAS FINAIS DO ESCALONADOR ================"]
        linhas.extend(tabela(
            ["Processo", "Nome", "Prio", "Chegada", "Burst", "E/S (bloq.)", "Término",
             "Espera (WT)", "Turnaround (TAT)", "Resposta", "Page Faults"],
            linhas_tabela))
        concluidos = [e for e in estats if e.fim is not None]
        linhas.append("")
        if concluidos:
            awt = sum(e.espera for e in concluidos) / len(concluidos)
            att = sum(e.tat for e in concluidos) / len(concluidos)
            art = sum(e.resposta for e in concluidos) / len(concluidos)
            linhas.append(f"* Tempo Médio de Espera (AWT)   : {awt:.2f} ms")
            linhas.append(f"* Tempo Médio de Retorno (ATT)  : {att:.2f} ms")
            linhas.append(f"* Tempo Médio de Resposta       : {art:.2f} ms")
        else:
            linhas.append("* Nenhum processo concluído ainda: médias indisponíveis.")
        utilizacao = self.ocupado / self.t * 100 if self.t else 0.0
        linhas.append(f"* Trocas de Contexto Totais     : {self.trocas} trocas")
        linhas.append(f"* Utilização Global da CPU      : {utilizacao:.0f}% "
                      f"({self.ocupado}ms ocupada de {self.t}ms; ociosa {self.ocioso}ms)")
        vazao = len(concluidos) / self.t if self.t else 0.0
        linhas.append(f"* Vazão (Throughput)            : {len(concluidos)} processo(s) em "
                      f"{self.t}ms ({vazao:.3f} proc/ms)")
        if virtual is not None:
            taxa = virtual.faults / virtual.acessos * 100 if virtual.acessos else 0.0
            linhas.append(f"* Memória: {virtual.acessos} acesso(s), {virtual.hits} HIT(s), "
                          f"{virtual.faults} PAGE FAULT(s) ({taxa:.1f}%)")
        linhas.append("")
        linhas.append("=" * 72)
        return linhas
