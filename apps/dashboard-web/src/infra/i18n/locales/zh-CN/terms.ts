import type { CatalogShape } from "@/infra/i18n/catalog";
import { terms } from "@/infra/i18n/domains/terms";

export const zhCNTerms = {
  "job": "一件长期的活。它有自己的工作区、频道和能力，很多 Task 在它里面跑。",
  "task": "Job 里的一次执行。它像一次函数调用——收参数、返回值、然后结束。",
  "step": "Task 走的一个 Step。每个 Step 都记下自己改了什么，所以你能一行一行读回去。",
  "value": "Agent 手上正拿着的一个 Python 对象。Task 结束时它被释放，但它交出去的东西留着。",
  "handle": "一个打开着的资源——文件、仓库、测试运行器。它有状态，而且会被关掉。",
  "function": "Agent 在这个 Task 里给自己写的函数。它一直在，后面的 Step 还能调。",
  "work_item": "Task 自己计划里的一个目标。它可以等别的目标，并且自带判定它算不算做完的条件。",
  "state": "它在哪儿——没开始、在跑、在等你、或者做完了。",
  "event": "你设一次的触发器——一个时间、一个外部调用、一个文件变了。它触发时，活儿自己就开始了。",
  "access": "它能不能自己做某件事。能力要装上，操作要授权；两样齐了才做，否则它停下来问你。",
  "plugin": "装进后端的东西，用来添加能力——按能力面分类，比如工具、技能或消息——供 Job 或 Task 使用。"
} as const satisfies CatalogShape<typeof terms>;
