import assert from 'node:assert/strict'
import test, { type TestContext } from 'node:test'
import { fixture, flush } from '../../test-utils/vueFixture.ts'

const alpha = { id: 'alpha', name: '算法组', my_role: 'owner' }
const beta = { id: 'beta', name: '研发组', my_role: 'owner' }

async function setup(t: TestContext, listResources: (id: string) => Promise<unknown>) {
  const page = fixture(t).component(new URL('./UserSpaces.vue', import.meta.url), {
    'vue-router': { useRouter: () => ({}) },
    'tdesign-vue-next': { MessagePlugin: { error() {} }, DialogPlugin: {} },
    '@/stores/auth': { useAuthStore: () => ({}) },
    '@/stores/settings': { useSettingsStore: () => ({}) },
    '@/api/chat': {},
    '@/utils/request': { get: async (path: string) => ({ data: [{ path }] }) },
    '@/api/spaces': {
      roleLevel: { owner: 4 },
      listSpaces: async () => [alpha, beta],
      listInvitations: async () => [],
      listMembers: async (id: string) => [{ user_id: id + '-member' }],
      listResources,
      listEvents: async (id: string) => [{ id: id + '-event' }],
    },
  })
  await flush()
  await page.vm.run(() => page.vm.detail(alpha))
  return page.vm
}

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
