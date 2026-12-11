# Plano: cadastro facial em segundo plano

## Objetivo

Hoje o botão **Cadastrar** fica preso até o Intelbras confirmar o rosto, o que leva em média 1 minuto. Isso acontece em `routes.cadastrar` → `DeviceFleet.register_member` → `create_user_with_face`.

O novo fluxo:

- o botão salva a foto, coloca o cadastro numa **fila** e responde em 1 a 2 s;
- o operador já pode cadastrar o próximo;
- o envio e a conferência no facial rodam numa thread, **com a mesma lógica de hoje**;
- se a foto for recusada ou der erro, aparece um **alerta fixo no topo da tela** com o nome do sócio.

## Decisões já tomadas (não reabrir)

1. O alerta fica **no topo de todas as telas**, **sem som**.
2. O alerta e a fila aparecem **só no PC que fez o cadastro**. A fila não vai para a sincronização nem para a nuvem.
3. **Tirar outra foto** reaproveita **a mesma matrícula**.
4. **A conferência fica igual à de hoje.** Não mexer em `_face_confirmed`, `_face_reading`, `_wait_for_user` nem nos retries e delays. Deixar "conferência mais leve" para outra entrega.
5. O **OK exame médico** (`renovar`) continua como está, síncrono.
6. **Sem checagem local de rosto.** Não adicionar biblioteca de detecção.
7. **Nome igual a um já na fila ou já cadastrado:** só avisar, não bloquear.

## Arquitetura

### Tabela nova (só deste PC, não sincronizada)

Criar em `app/db.py`, dentro de `init_db()`:

```sql
CREATE TABLE IF NOT EXISTS registration_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    registration TEXT NOT NULL UNIQUE,
    pool TEXT,                 -- mesmo formato de members.pool (normalize_pool_ids)
    photo_path TEXT NOT NULL,  -- JPEG já pronto (prepare_face_photo)
    state TEXT NOT NULL,       -- queued | sending | done | failed
    error TEXT,                -- mensagem mostrada no alerta quando failed
    requested_at TEXT NOT NULL,-- hora do clique em Cadastrar
    finished_at TEXT,
    member_id INTEGER          -- preenchido quando done
)
```

Funções em `db.py`:
- `create_job`
- `get_job`
- `list_jobs`: ativas mais as concluídas há pouco
- `next_queued_job`
- `set_job_state`
- `delete_job`
- `reset_interrupted_jobs`: as que estão em `sending` voltam para `queued`
- `pending_job_count`
- `name_in_use(name)`: compara sem diferenciar maiúsculas e minúsculas, em `members` e nos jobs ativos

**O sócio só entra em `members` depois do facial confirmar.** Assim a sincronização (`sync.py`), o outro PC e o Supabase não mudam: nunca recebem alguém que não está no aparelho.

### Módulo novo: `app/registration_queue.py`

- `enqueue(name, pool, photo_path, registration=None) -> (job, warning)`
  - gera a matrícula **na hora de entrar na fila** (veja a armadilha 1 abaixo);
  - preenche `warning` se `name_in_use`;
  - acorda o worker.
- `start_registration_worker()` e `stop_registration_worker()`, no mesmo molde de `start_sync_worker` e `start_expiry_worker`.
- O worker:
  - pega o próximo `queued`;
  - marca `sending`;
  - roda o cadastro dentro de `updater.busy_operation()`;
  - chama `fleet_for_pool(pool).register_member(name, photo_path, registration=job.registration)`.
- **Se der certo:**
  - `db.create_member(...)` com `expires_at = exam_expires_from(requested_at)`, ou seja, a hora do clique e não a da confirmação;
  - `request_sync()`;
  - job vai para `done` com `member_id`.
- **Se der `DeviceError` ou `FaceIDConflict`:**
  - job vai para `failed` com `str(exc)`;
  - **a foto fica guardada** até o operador descartar ou refazer;
  - o rollback no aparelho já acontece dentro de `create_user_with_face` e `DeviceFleet.register_member`. Não duplicar.
- **Se der outra exceção:** `failed` com "Erro inesperado: ..." e `logger.exception`.

### Um cadastro por vez em cada facial

- Ter um `threading.Lock` por `base_url`, num dicionário do módulo.
- Antes de chamar o fleet, o job pega os locks dos faciais dele **em ordem fixa** (URLs ordenadas), para nunca travar um no outro.
- Rodar **2 threads de worker**. Assim, um job só da térmica não espera atrás de um job só da normal.
- Um job das duas piscinas segura os dois locks. Dentro do `DeviceFleet` os dois faciais continuam em paralelo, como hoje.

### Programa fechado ou reiniciado no meio

Ao iniciar o worker, os jobs que estavam em `sending` precisam ser retomados:

1. tentar `client.delete_user(registration=...)` nos faciais do job, ignorando `DeviceError` (pode nem ter chegado lá);
2. voltar o job para `queued`.

Assim o cadastro é refeito do zero com a foto salva, do mesmo jeito que `update_member_face` recria.

Ligar o worker em `app/main.py`, nos dois lugares onde hoje se chama `start_sync_worker()`: no `main()` e no hook de request.

### Atualização automática

- `updater.install()` e `updater.rollback()` já recusam quando `_busy > 0`. Também precisam recusar quando `registration_queue.pending_count() > 0` (jobs `queued` ou `sending`), com a mensagem "Há cadastros em andamento. Tente em instantes."
- Importar dentro da função, para não criar import circular.
- O worker usa `busy_operation()` em cada job. Se uma instalação estiver em curso, o job espera e tenta de novo depois, sem virar `failed`.

## Rotas (`app/routes.py`)

- **`POST /cadastrar`**
  - Mantém as mesmas validações: nome, piscina, foto, extensão, `_save_upload`.
  - Em vez de chamar o fleet, chama `registration_queue.enqueue`.
  - Resposta JSON: `{"ok": true, "job_id": ..., "warning": "...", "message": "NOME entrou na fila do Intelbras."}`.
  - Sem JS, mantém o fallback: `flash` e redirecionar para `/cadastrar`.
  - Continua com `@_blocks_update`.
  - **Refazer:** o campo opcional `retake_of=<job_id>` (só jobs `failed`) reaproveita a matrícula. Apagar o job antigo e a foto antiga **antes** de enfileirar o novo, porque `registration` é UNIQUE.
- **`GET /cadastros/fila`**, em JSON:
  - jobs `queued`, `sending` e `failed`, mais os `done` dos últimos 2 minutos;
  - cada um com `id`, `name`, `pool_label`, `state`, `error` e `member_id`.
- **`POST /cadastros/<id>/descartar`**: só para `failed`. Apaga o job e a foto. O facial já foi limpo pelo rollback.
- **`GET /cadastrar?refazer=<id>`**: abre o formulário com nome e piscinas do job `failed` preenchidos e o `retake_of` num campo escondido.

## Telas

### `templates/cadastrar.html`

- Depois do OK, **não redirecionar para `/membros`**. Em vez disso:
  - limpar o formulário (nome, foto, preview, piscinas);
  - mostrar `message`, e `warning` se vier;
  - deixar o botão **Usar câmera** pronto para o próximo.
- O "Cadastrando, aguarde" passa a durar só o upload.
- Abaixo do formulário, mostrar o bloco **"Cadastros em andamento"**:
  - lista vinda de `/cadastros/fila`;
  - estados: *Na fila*, *Enviando ao Intelbras*, *✅ Liberado*, *❌ erro + mensagem*;
  - os `failed` têm os botões **Tirar outra foto** (vai para `?refazer=id`) e **Descartar**.
- Remover o bloco que hoje limpa a foto quando a mensagem é `FACE_NOT_ACCEPTED_MSG`: a recusa agora chega pelo alerta.

### `templates/base.html`: alerta no topo de todas as telas

- Uma `div` de alerta no topo, junto aos outros `flash-error` (perto de `lan-ip-warning`).
- Um script curto consulta `/cadastros/fila` a cada 3 s e mostra **um alerta por job `failed`**, por exemplo:
  > ❌ Cadastro de **JOÃO SILVA** não foi concluído: *(mensagem)* — [Tirar outra foto] [Descartar]
- O alerta não some sozinho, só por esses dois botões. **Sem som.**
- Na própria tela de cadastro o alerta aparece igual (pode repetir a lista).

### `templates/membros.html`

Nada muda: o sócio só aparece depois de liberado.

## Armadilhas encontradas na leitura

1. **Matrícula repetida.** Hoje a matrícula é `AP{int(time.time()) % 100000000:08d}`, em `DeviceFleet.register_member` e `create_user_with_face`, e **muda só uma vez por segundo**. Com fila, dois cadastros no mesmo segundo ganhariam a mesma matrícula.
   - Gerar em `enqueue` uma que não exista em `members`, `registration_jobs` nem `member_deletions`. Pode ser somando 1 até achar uma livre.
   - Continuar dentro de `registration_fits_panel`: só letras e números, até 11 caracteres.
   - Sempre passar `registration=` explicitamente ao fleet.
2. **A foto vai ao facial por arquivo.** `_save_upload` já devolve o JPEG final, então o job guarda esse caminho.
   - Não apagar a foto no erro, ao contrário do `cadastrar` atual: ela é necessária para refazer e mostrar.
   - Apagar só em **Descartar** ou **Refazer**.
3. **O `_photo_lock` e o `_ensure_jpeg_file`** já protegem o envio paralelo da mesma foto aos dois faciais. Não mexer.
4. **Fechar a aba** dispara `schedule_close_prompt` (`app/tray.py`). Se o operador confirmar o fechamento com fila pendente, a retomada ao abrir de novo cobre o caso. É opcional, mas bom: incluir "há N cadastros em andamento" no texto da confirmação.
5. **`FaceIDConflict`** já tem mensagem pronta para o operador. Mostrar `str(exc)` no alerta, como hoje.

## Testes

Criar `scripts/test_background_registration.py` no estilo dos outros `scripts/test_*.py`, usando `FakeClient` e `PhotoDevice` de `test_face_and_block.py` e `test_face_id_conflict.py`. Casos:

1. **Fila liberando:** enfileirar devolve na hora, o worker conclui, o sócio aparece em `members` com o vencimento calculado pela hora do clique, e o job fica `done`.
2. **Foto recusada:** o job fica `failed` com `FACE_NOT_ACCEPTED_MSG`, nada entra em `members`, a foto continua no disco e o facial fica sem o usuário.
3. **Refazer:** com `retake_of`, o novo job usa a mesma matrícula, o job antigo e a foto antiga somem, e o novo conclui.
4. **Descartar:** apaga o job e a foto.
5. **Dois cadastros no mesmo segundo:** recebem matrículas diferentes.
6. **Um por vez no mesmo facial:** dois jobs no mesmo facial nunca rodam ao mesmo tempo. Jobs em faciais diferentes rodam em paralelo.
7. **Retomada:** um job em `sending` ao iniciar é apagado do facial fake e volta para `queued`.
8. **Atualização:** `install()` recusa com fila pendente.
9. **Nome repetido:** gera `warning` e mesmo assim enfileira.

Rodar também os testes que já existem, para confirmar que nada mudou na conferência:
- `test_panel_registration.py`
- `test_fast_registration.py`
- `test_face_id_conflict.py`
- `test_rollback_and_check.py`

## Fechamento

- Subir a versão em `app/version.py`.
- Nota curta no `README.md`, em Funcionalidades: "cadastro confirma em segundo plano; erro aparece no topo da tela".
- Branch `feat/background-registration` e PR, como nas entregas anteriores.
- **Teste no clube antes de liberar:**
  - cadastrar 3 pessoas seguidas sem esperar;
  - cadastrar 1 com foto ruim (rosto coberto) e ver o alerta;
  - usar **Tirar outra foto** e confirmar a mesma matrícula;
  - fechar e abrir o programa com 1 cadastro na fila.
