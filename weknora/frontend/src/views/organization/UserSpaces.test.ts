import assert from 'node:assert/strict'
import test, { type TestContext } from 'node:test'
import { fixture, flush } from '../../test-utils/vueFixture.ts'

const alpha = { id: 'alpha', name: '算法组', my_role: 'owner' }
const beta = { id: 'beta', name: '研发组', my_role: 'owner' }

async function setup(t: TestContext, listResources: (id: string) => Promise<unknown>, options: {
  get?: (path: string) => Promise<unknown>
  shareResource?: (...args: unknown[]) => Promise<void>
  createSession?: () => Promise<unknown>
  confirm?: (dialog: { body: string }) => void
} = {}) {
  const page = fixture(t).component(new URL('./UserSpaces.vue', import.meta.url), {
    'vue-router': { useRouter: () => ({}) },
    'tdesign-vue-next': { MessagePlugin: { error() {} }, DialogPlugin: { confirm: options.confirm } },
    '@/stores/auth': { useAuthStore: () => ({}) },
    '@/stores/settings': { useSettingsStore: () => ({ selectAgent() {} }) },
    '@/api/chat': { createSessions: options.createSession },
    '@/utils/request': { get: options.get ?? (async (path: string) => ({ data: [{ path }] })) },
    '@/api/spaces': {
      roleLevel: { owner: 4 },
      listSpaces: async () => [alpha, beta],
      listInvitations: async () => [],
      listMembers: async (id: string) => [{ user_id: id + '-member' }],
      listResources,
      shareResource: options.shareResource,
      listEvents: async (id: string) => [{ id: id + '-event' }],
    },
  })
  await flush()
  await page.vm.run(() => page.vm.detail(alpha))
  return page.vm
}

test('sharing an existing resource uses its saved permissions, while new grants start off', async t => {
  const existing = { id: 'kb', name: '项目资料', tenant_id: 1 }
  const fresh = { id: 'new', name: '新资料', tenant_id: 1 }
  const updatedAt = '2026-12-11T00:00:00Z'
  const submitted: unknown[][] = []
  const vm = await setup(t, async () => [{
    ...existing, kind: 'knowledge_base', source_tenant_id: 1,
    grant: { id: 'grant', updated_at: updatedAt, allow_edit: true, allow_download: true },
  }], {
    get: async path => ({ data: path === '/api/v1/knowledge-bases' ? [existing, fresh] : [] }),
    shareResource: async (...args) => { submitted.push(args) },
  })
  await vm.run(vm.openShare)
  vm.choice = 'knowledge_base:1:kb'
  assert.equal(vm.allowEdit, true)
  assert.equal(vm.allowDownload, true)
  vm.choice = 'knowledge_base:1:new'
  assert.equal(vm.allowEdit, false)
  assert.equal(vm.allowDownload, false)
  vm.choice = 'knowledge_base:1:kb'
  vm.allowDownload = false
  await vm.run(vm.share)
  assert.deepEqual(submitted[0]?.slice(2), [true, false, `grant@${updatedAt}`])
})

test('the space warns before revoking knowledge and does not start a chat with a blocked agent', async t => {
  const kb = { id: 'kb', kind: 'knowledge_base', dependent_agents: ['测试助手'] }
  const agent = { id: 'agent', kind: 'agent', source_tenant_id: 1, unavailable_reason: 'knowledge_unavailable' }
  const dialogs: string[] = []
  let sessionAttempts = 0
  const vm = await setup(t, async () => [kb, agent], {
    confirm: dialog => { dialogs.push(dialog.body) },
    createSession: async () => { sessionAttempts++; return { data: { id: 'chat' } } },
  })
  vm.confirmUnshare(vm.resources[0])
  assert.match(dialogs[0] ?? '', /测试助手/)
  await vm.useResource(vm.resources[1])
  assert.equal(sessionAttempts, 0)
})

test('switching spaces clears the previous details during loading and after a failed request', async t => {
  let failBeta!: (reason: Error) => void
  let available = false
  const pending = new Promise<unknown>((_resolve, reject) => { failBeta = reject })
  const vm = await setup(t, async id =>
    id === beta.id && !available ? pending : [{ id: id + '-resource' }],
  )
  assert.equal(vm.resources[0].id, 'alpha-resource')
  const entering = vm.run(() => vm.detail(beta))

  assert.equal(vm.selected.id, beta.id)
  assert.equal(vm.manage, false)
  assert.equal(vm.publish, false)
  for (const key of ['members', 'resources', 'events', 'pendingInvites']) {
    assert.equal(vm[key].length, 0, key + ' cannot show data for the previous space')
  }
  failBeta(new Error('resource request failed'))
  await entering
  assert.match(vm.error, /resource request failed/)
  assert.equal(vm.resources.length, 0)
  assert.equal(vm.manage, false)

  available = true
  await vm.run(vm.refresh)
  assert.equal(vm.error, '')
  assert.equal(vm.resources[0].id, 'beta-resource')
  assert.equal(vm.members[0].user_id, 'beta-member')
  assert.equal(vm.manage, true)
})

test('leaving a space while it is loading discards its late response', async t => {
  let finishBeta!: (value: unknown) => void
  const pending = new Promise<unknown>(resolve => { finishBeta = resolve })
  const vm = await setup(t, async id => id === beta.id ? pending : [{ id: 'alpha-resource' }])
  const entering = vm.run(() => vm.detail(beta))
  vm.leaveSpace()
  finishBeta([{ id: 'beta-resource' }])
  await entering

  assert.equal(vm.selected, null)
  assert.equal(vm.resources.length, 0)
  assert.equal(vm.members.length, 0)
})
