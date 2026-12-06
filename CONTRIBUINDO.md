# Divisão de tarefas e fluxo de trabalho

| Responsável | Tarefa | Onde |
|---|---|---|
| Miguel Monteiro | Árvore, CRUD, disco, alocação contígua/indexada, mapa, shell | `fs.py`, `disk.py`, `allocation.py`, `main.py`, `diagnostico.mapa_disco` |
| Giovanna Costa | Alocação encadeada | `allocation.Encadeada` |
| Giovanna Costa | Relatório de fragmentação | `diagnostico.relatorio_fragmentacao` |
| Giovanna Costa | Compactação | `diagnostico.compactar` |
| Miguel Monteiro | Fila de E/S e escalonadores de HDD (FCFS, SSTF, SCAN, C-SCAN) | `io_request.py`, `scheduler.py`, comandos `disk_sched`/`io_queue` em `main.py` |
| Giovanna Costa | SSD: páginas, GC, TRIM e wear leveling | `ssd.py` |
| Giovanna Costa | RAID 5: stripes, paridade XOR, falha e recuperação | `raid.py` |
| Miguel Monteiro | ACL, criptografia, anti-vírus | `acl.py`, `cripto.py`, `antivirus.py` |
| Miguel Monteiro | Região reservada, fragmentação externa, compactação, integração e shell de memória | `mem_reservada.py`, `memoria.py`, `processo.py`, `main.py` |
| Giovanna Costa | Memória virtual: paginação, tradução, page fault, swap, LRU | `mem_virtual.py` |
| Miguel Monteiro | Processos com perfil de E/S, syscalls agendadas/aleatórias, bloqueio e desbloqueio | `processo.py`, `syscall.py`, `memoria.py`, `main.py` |
| Miguel Monteiro | Threads e mutex: disputa, bloqueio e fila de espera | `mutex.py`, `main.py` |
| Giovanna Costa | Escalonador de CPU Priority_RR e RR com quantum, `run_simulation` e métricas | `escalonador_cpu.py`, `main.py` |
| Giovanna Costa | Roteiro demonstrativo da Etapa 5 | `exemplos/demo_etapa5.txt` |
| Miguel Monteiro | Testes de syscalls, mutex e integração de processos | `tests/test_etapa5.py` |
| Giovanna Costa | Testes do escalonador de CPU | `tests/test_escalonador_cpu.py` |

## Fluxo com Git
1. `main` fica sempre funcionando.
2. Cada pessoa trabalha na sua branch (`miguel/estapa2-escalonamento`, `giovanna/etapa2-raid`, ...).
3. Commits pequenos e com mensagem clara (ex.: `feat: integra raid ao sistema de arquivos`).
4. A outra pessoa revisa e faz o merge.