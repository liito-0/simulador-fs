"""Testes da Etapa 5: escalonador Priority_RR, métricas, syscalls, mutex e CLI."""
import contextlib
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from escalonador_cpu import (CPUError, SimuladorCPU, parse_syscall, parse_syscalls,
                             parse_tempo, parse_threads)
from memoria import GerenciadorMemoria
from syscall import Syscall, SyscallError
from main import executar
from disk import Disk
from fs import FileSystem
from seguranca import Seguranca

KB = 1024
RAM_PEQUENA = 4 * 1024 ** 2 + 2 * 4 * KB    # 2 molduras de 4KB na região dinâmica


def novo(ram=8 * 1024 ** 2, seed=1):
    mem = GerenciadorMemoria(ram_total=ram, reservada=4 * 1024 ** 2, relatorio_a_cada=0)
    return mem, SimuladorCPU(mem, seed=seed)


def criar(mem, nome, burst, prioridade=1, chegada=0, syscalls=None, paginas=None,
          tamanho=16 * KB, tipo="normal"):
    return mem.criar_processo(nome, tamanho, tipo, "root", burst=burst, prioridade=prioridade,
                              syscalls=syscalls, referencias_paginas=paginas,
                              tempo_chegada=chegada)


class TestParsing(unittest.TestCase):
    def test_tempo_aceita_ms(self):
        self.assertEqual(parse_tempo("8ms"), 8)
        self.assertEqual(parse_tempo("8"), 8)
        with self.assertRaises(CPUError):
            parse_tempo("abc")

    def test_syscall_formato_do_enunciado_e_legado(self):
        s = parse_syscall("read_disk at 3ms (duration: 4ms)")
        self.assertEqual((s.tipo, s.instante_disparo, s.duracao_bloqueio), ("read_disk", 3, 4))
        s = parse_syscall("read_disk:3:4")
        self.assertEqual((s.tipo, s.instante_disparo, s.duracao_bloqueio), ("read_disk", 3, 4))
        self.assertEqual(parse_syscalls(["random"]), ([], True))
        with self.assertRaises(SyscallError):
            parse_syscall("read_disk at 3ms (duration: 0ms)")
        with self.assertRaises(SyscallError):
            parse_syscall("lixo")

    def test_thread(self):
        self.assertEqual(parse_threads(["T1 lock Buf at 4ms hold 3ms"]), [("T1", "Buf", 4, 3)])
        with self.assertRaises(CPUError):
            parse_threads(["T1 lock Buf at 4ms hold 3ms", "T1 lock Buf at 5ms hold 1ms"])
        with self.assertRaises(CPUError):
            parse_threads(["xx"])


class TestEscalonador(unittest.TestCase):
    def test_priority_rr_ordem_e_metricas(self):
        mem, sim = novo()
        criar(mem, "A", 4, 1)
        criar(mem, "B", 4, 1)
        criar(mem, "C", 3, 2)
        linhas = sim.escalonar(2)
        texto = "\n".join(linhas)
        for esperado in ("[0ms - 2ms] Executando PID 100 (A)", "[2ms - 4ms] Executando PID 101 (B)",
                         "[4ms - 6ms] Executando PID 100 (A)", "[6ms - 8ms] Executando PID 101 (B)",
                         "[8ms - 10ms] Executando PID 102 (C)", "[10ms - 11ms] Executando PID 102 (C)"):
            self.assertIn(esperado, texto)
        e = sim.stats
        self.assertEqual((e[100].espera, e[100].tat), (2, 6))
        self.assertEqual((e[101].espera, e[101].tat), (4, 8))
        self.assertEqual((e[102].espera, e[102].tat), (8, 11))
        self.assertEqual(sim.trocas, 4)
        self.assertEqual(sim.t, 11)
        self.assertIn("AWT", texto)
        self.assertIn("4.67 ms", texto)
        self.assertTrue(all(p.estado == "CONCLUIDO" for p in mem.processos.values()))

    def test_syscall_bloqueia_e_desbloqueia_no_instante(self):
        mem, sim = novo()
        a = criar(mem, "A", 4, 1, syscalls=[Syscall("read_disk", 2, 3)])
        criar(mem, "B", 2, 2)
        texto = "\n".join(sim.escalonar(10))
        self.assertIn("[0ms - 2ms] Executando PID 100 (A) | Dispara Syscall read_disk -> "
                      "Estado BLOQUEADO (até t=5ms)", texto)
        self.assertIn("[2ms - 4ms] Executando PID 101 (B)", texto)
        self.assertIn("CPU ociosa", texto)
        self.assertIn("[5ms]       Evento E/S: PID 100 (A) encerra read_disk", texto)
        e = sim.stats
        self.assertEqual((e[100].fim, e[100].tat, e[100].espera, e[100].bloqueio), (7, 7, 0, 3))
        self.assertEqual((e[101].fim, e[101].espera), (4, 2))
        self.assertEqual((sim.ocupado, sim.ocioso), (6, 1))
        self.assertEqual(a.estado, "CONCLUIDO")

    def test_preempcao_por_prioridade_e_chegada(self):
        mem, sim = novo()
        criar(mem, "baixa", 4, 2)
        criar(mem, "alta", 2, 1, chegada=1)
        texto = "\n".join(sim.escalonar(10))
        self.assertIn("[0ms - 1ms] Executando PID 100 (baixa) | Preemptado por prioridade maior (PID 101)", texto)
        self.assertIn("[1ms - 3ms] Executando PID 101 (alta) | PID 101 CONCLUÍDO!", texto)
        self.assertIn("[3ms - 6ms] Executando PID 100 (baixa) | PID 100 CONCLUÍDO!", texto)

    def test_rr_ignora_prioridade(self):
        mem, sim = novo()
        criar(mem, "A", 2, 5)
        criar(mem, "B", 2, 1)
        texto = "\n".join(sim.escalonar(1, "RR"))
        self.assertIn("[0ms - 1ms] Executando PID 100 (A)", texto)
        self.assertIn("[1ms - 2ms] Executando PID 101 (B)", texto)

    def test_ciclo_de_vida(self):
        mem, sim = novo()
        p = criar(mem, "A", 3, 1, syscalls=[Syscall("io", 1, 2)])
        self.assertEqual(p.estado, "PRONTO")
        sim.run_simulation(p, 1)
        self.assertEqual(p.estado, "BLOQUEADO")
        with self.assertRaises(CPUError):
            sim.run_simulation(p, 1)
        sim.escalonar(2)
        self.assertEqual(p.estado, "CONCLUIDO")

    def test_syscall_aleatoria_sorteia_io(self):
        mem, sim = novo(seed=3)
        p = criar(mem, "A", 6, 1)
        p.io_aleatorio = True
        sim.sincronizar()
        self.assertEqual(len(p.syscalls), 1)
        self.assertTrue(1 <= p.syscalls[0].instante_disparo <= 5)
        sim.escalonar(2)
        self.assertEqual(p.estado, "CONCLUIDO")
        self.assertGreaterEqual(sim.stats[p.pid].bloqueio, 1)

    def test_sem_processos(self):
        mem, sim = novo()
        with self.assertRaises(CPUError):
            sim.escalonar(2)
        mem, sim = novo()
        criar(mem, "A", 1)
        with self.assertRaises(CPUError):
            sim.escalonar(0)


class TestPaginasNoEscalonador(unittest.TestCase):
    def test_run_simulation_mostra_hit_fault_e_lru(self):
        mem, sim = novo(ram=RAM_PEQUENA)
        p = criar(mem, "A", 4, paginas=[0, 1, 0, 2])
        texto = "\n".join(sim.run_simulation(p, 4))
        self.assertIn("--- STEP 1 (t=1ms) | Executando PID 100 (A) ---", texto)
        self.assertIn("Página Lógica 00 -> [PAGE FAULT!]", texto)
        self.assertIn("Página Lógica 00 -> [RAM: Moldura 00 - HIT] | Histórico LRU: Pág 00 atualizada (t=3ms)", texto)
        # a página 1 é a menos recentemente usada quando a 2 chega
        self.assertIn("Substituição LRU: Página Lógica 1 do PID 100 (A) (não usada há 2ms)", texto)
        self.assertIn("[RESUMO DA GERÊNCIA DE MEMÓRIA (RAM DINÂMICA)]", texto)
        self.assertIn("t = 4 ms", texto)
        self.assertEqual(p.estado, "CONCLUIDO")

    def test_referencias_dinamicas_quando_nao_informadas(self):
        mem, sim = novo(ram=RAM_PEQUENA)
        p = criar(mem, "A", 5)
        sim.sincronizar()
        self.assertEqual(len(p.referencias_paginas), 5)
        self.assertTrue(all(0 <= x < 4 for x in p.referencias_paginas))
        sim.escalonar(2)
        self.assertEqual(mem.virtual.acessos, 5)

    def test_run_simulation_retorna_ao_pronto_apos_passos(self):
        mem, sim = novo()
        p = criar(mem, "A", 5, paginas=[0])
        sim.run_simulation(p, 2)
        self.assertEqual((p.estado, p.burst_restante), ("PRONTO", 3))
        with self.assertRaises(CPUError):
            sim.run_simulation(p, 0)

    def test_pagina_invalida_nao_trava_processo(self):
        mem, sim = novo()
        p = criar(mem, "A", 3, paginas=[99])
        with self.assertRaises(Exception):
            sim.run_simulation(p, 1)
        self.assertEqual(p.estado, "PRONTO")

    def test_processo_critico_nao_usa_memoria_virtual(self):
        mem, sim = novo()
        criar(mem, "K", 3, tipo="critical", tamanho=64 * KB)
        sim.escalonar(2)
        self.assertEqual(mem.virtual.acessos, 0)


class TestMutexEmSimulacao(unittest.TestCase):
    def test_thread_bloqueia_ao_disputar_mutex_e_recebe_na_liberacao(self):
        mem, sim = novo()
        p = criar(mem, "A", 6, paginas=[0])
        sim.registrar_planos(p, [("T1", "Buf", 1, 3), ("T2", "Buf", 2, 2)])
        texto = "\n".join(sim.run_simulation(p, 2))
        t1, t2 = p.threads
        self.assertIn("[t=1ms] Thread T1 (PID 100) tenta acessar Região Crítica ('Buf').", texto)
        self.assertIn("Mutex [LIVRE] -> T1 adquire o Mutex [BLOQUEADO].", texto)
        self.assertIn("Mutex [BLOQUEADO por T1 (PID 100)]!", texto)
        self.assertIn("EXECUTANDO -> BLOQUEADO (Aguardando Mutex)", texto)
        self.assertEqual(t2.estado, "BLOQUEADO")
        self.assertIs(sim.mutexes["Buf"].proprietario, t1)
        sim.escalonar(10)
        self.assertEqual((t1.estado, t2.estado), ("CONCLUIDO", "CONCLUIDO"))
        self.assertTrue(sim.mutexes["Buf"].livre)

    def test_lock_e_unlock_manuais(self):
        mem, sim = novo()
        p = criar(mem, "A", 3)
        q = criar(mem, "B", 3)
        sim.criar_thread(p, "T1")
        sim.criar_thread(q, "T2")
        sim.lock(p, "T1", "M")
        saida = "\n".join(sim.lock(q, "T2", "M"))
        self.assertIn("Aguardando Mutex", saida)
        saida = "\n".join(sim.unlock(p, "T1", "M"))
        self.assertIn("T2 (PID 101): BLOQUEADO -> EXECUTANDO", saida)
        self.assertIs(sim.mutexes["M"].proprietario, q.threads[0])
        with self.assertRaises(Exception):
            sim.unlock(p, "T1", "M")   # não é mais o proprietário
        with self.assertRaises(CPUError):
            sim.criar_thread(p, "T1")


class TestCLIEtapa5(unittest.TestCase):
    def setUp(self):
        self.sec = Seguranca(iteracoes=1000)
        self.fs = FileSystem(Disk(16, 4096), seguranca=self.sec)
        self.fs.mem = GerenciadorMemoria(sec=self.sec, relatorio_a_cada=0)
        self.fs.cpu_seed = 5
        self.sec.login("root", "root")

    def rodar(self, comando):
        saida = io.StringIO()
        with contextlib.redirect_stdout(saida):
            executar(self.fs, comando)
        return saida.getvalue()

    def test_fluxo_completo_com_sintaxe_do_enunciado(self):
        saida = self.rodar('create_process --name "App_Web" --burst 8ms --priority 1 '
                           '--syscall "read_disk at 3ms (duration: 4ms)"')
        self.assertIn("[CRIAÇÃO DE PROCESSO] PID: 100 | Nome: App_Web | Prioridade: 1 (Alta)", saida)
        self.assertIn("Syscall/I/O  : Agendada para t=3ms (Duração do Bloqueio: 4ms)", saida)
        self.assertIn("Estado Inicial: PRONTO", saida)
        saida = self.rodar('create_process --name "App_Render" --burst 5ms --priority 2 --syscall "random"')
        self.assertIn("Prioridade: 2 (Baixa)", saida)
        self.assertIn("Evento Aleatório Habilitado", saida)
        saida = self.rodar("run_simulation --process App_Web --steps 3")
        self.assertIn("--- STEP 3 (t=3ms)", saida)
        self.assertIn("[SYSCALL DETECTADA]", saida)
        self.assertIn("Desbloqueio em t=7ms", saida)
        saida = self.rodar("schedule --algorithm Priority_RR --quantum 2ms")
        self.assertIn("LINHA DO TEMPO DA CPU", saida)
        self.assertIn("Turnaround", saida)
        self.assertIn("Trocas de Contexto Totais", saida)
        self.assertIn("Utilização Global da CPU", saida)
        self.assertIn("Tempo Médio de Espera (AWT)", self.rodar("metrics"))

    def test_thread_na_criacao_e_mutex_status(self):
        self.rodar('create_process --name P --burst 6ms '
                   '--thread "T1 lock Buf at 1ms hold 3ms" --thread "T2 lock Buf at 2ms hold 2ms"')
        saida = self.rodar("run_simulation --process P --steps 2")
        self.assertIn("Aguardando Mutex", saida)
        self.assertIn("BLOQUEADO (aguardando 'Buf')", self.rodar("mutex_status"))

    def test_burst_menor_que_instante_da_thread_e_rejeitado(self):
        with self.assertRaises(CPUError):
            self.rodar('create_process --name P --burst 2ms --thread "T1 lock Buf at 5ms hold 1ms"')
        self.assertNotIn("P", self.fs.mem.processos)

    def test_comandos_invalidos(self):
        with self.assertRaises(Exception):
            self.rodar("schedule --algorithm Priority_RR")
        with self.assertRaises(CPUError):
            self.rodar("run_simulation --process inexistente --steps 1")
        self.rodar("create_process --name P --burst 2")
        with self.assertRaises(CPUError):
            self.rodar("schedule --algorithm XYZ --quantum 2ms")


if __name__ == "__main__":
    unittest.main()
