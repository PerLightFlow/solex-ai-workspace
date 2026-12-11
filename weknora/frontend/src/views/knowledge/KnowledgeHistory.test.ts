import assert from 'node:assert/strict'
import test from 'node:test'
import { fixture, flush } from '../../test-utils/vueFixture.ts'

test('switching documents clears previous versions during loading and after an error', async t => {
  let failSecond!: (reason: Error) => void
  const pending = new Promise((_resolve, reject) => { failSecond = reject })
  let retry = false
  const { vm } = fixture(t).component(new URL('./KnowledgeHistory.vue', import.meta.url), {
    'vue-router': {
      useRoute: () => ({ params: { kbId: 'kb' } }),
      useRouter: () => ({}),
    },
    'tdesign-vue-next': { DialogPlugin: {}, MessagePlugin: {} },
    '@/utils/request': {
      get: async (path: string) => {
        if (path.endsWith('/first/versions')) return { data: { versions: [{ id: 41 }], revision: 'first-revision' } }
        if (path.endsWith('/second/versions')) {
          if (!retry) return pending
          return { data: { versions: [{ id: 70 }], revision: 'second-revision' } }
        }
        return { data: [] }
      },
    },
  })
  await flush()
  await vm.run(() => vm.history('first'))
  assert.equal(vm.versions[0].id, 41)

  const switching = vm.run(() => vm.history('second'))
  assert.equal(vm.id, 'second')
  assert.equal(vm.versions.length, 0)
  assert.equal(vm.revision, '')

  failSecond(new Error('文档版本加载失败'))
  await switching
  assert.match(vm.error, /文档版本加载失败/)
  assert.equal(vm.versions.length, 0)
  assert.equal(vm.revision, '')

  retry = true
  await vm.run(() => vm.history(vm.id))
  assert.equal(vm.error, '')
  assert.equal(vm.versions[0].id, 70)
  assert.equal(vm.revision, 'second-revision')
})
